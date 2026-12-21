"""Policy-as-code: deterministic rules that decide the verdict.

The model never decides whether a plan is safe. These rules do, the same way every time.
The model's job is to explain the findings, connect them, and suggest the safe way to make the change.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, List, Optional

from .plan import Change, Plan

STATEFUL = {"aws_db_instance", "aws_rds_cluster", "aws_s3_bucket", "aws_dynamodb_table",
            "aws_ebs_volume", "aws_efs_file_system", "aws_elasticache_replication_group"}
OPEN_CIDRS = {"0.0.0.0/0", "::/0"}
WEB_PORTS = {80, 443}
COST_LIMIT = 500.0          # USD/month increase that needs a human sign-off
SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


@dataclass
class Finding:
    rule: str
    severity: str           # high blocks the plan, medium needs review
    address: str
    title: str
    detail: str
    fix: str

    def to_dict(self) -> Dict[str, str]:
        return asdict(self)


def destroys_data(c: Change) -> Optional[Finding]:
    if c.type in STATEFUL and c.action in ("delete", "replace"):
        why = ""
        if c.replace_paths:
            why = " Replacement is forced by: " + ", ".join(".".join(map(str, p)) for p in c.replace_paths) + "."
        return Finding("TF001", "high", c.address, f"Stateful resource will be {c.action}d",
                       f"{c.type} holds data; {c.action} destroys the existing one.{why}",
                       "Take a snapshot first and migrate (for encryption: copy the snapshot with encryption on, "
                       "restore it as a new instance, switch over). Add `lifecycle { prevent_destroy = true }`.")
    return None


def _rules_open_to_world(c: Change) -> List[Dict[str, Any]]:
    s = c.state
    if c.type == "aws_security_group_rule" and s.get("type") == "ingress":
        return [s]
    if c.type == "aws_security_group":
        return list(s.get("ingress") or [])
    return []


def open_ingress(c: Change) -> Optional[Finding]:
    if c.action == "delete":
        return None
    for r in _rules_open_to_world(c):
        cidrs = set(r.get("cidr_blocks") or []) | set(r.get("ipv6_cidr_blocks") or [])
        lo, hi = r.get("from_port", 0), r.get("to_port", 65535)
        if cidrs & OPEN_CIDRS and not (lo == hi and lo in WEB_PORTS):
            ports = f"port {lo}" if lo == hi else f"ports {lo}-{hi}"
            return Finding("TF002", "high", c.address, f"Ingress from the whole internet on {ports}",
                           f"{', '.join(sorted(cidrs & OPEN_CIDRS))} can reach {ports} ({r.get('protocol', 'any')}).",
                           "Restrict cidr_blocks to a known range or VPN, or use SSM Session Manager instead of SSH.")
    return None


def public_bucket(c: Change) -> Optional[Finding]:
    s = c.state
    if c.action == "delete":
        return None
    if c.type == "aws_s3_bucket_public_access_block":
        off = [k for k in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets")
               if s.get(k) is False]
        if off:
            return Finding("TF003", "high", c.address, "S3 public access protection turned off",
                           f"{s.get('bucket', 'bucket')}: {', '.join(off)} set to false.",
                           "Keep all four settings true. Share objects with presigned URLs or CloudFront instead.")
    if c.type == "aws_s3_bucket_acl" and s.get("acl") in ("public-read", "public-read-write"):
        return Finding("TF003", "high", c.address, "S3 bucket ACL is public", f"acl = {s['acl']}.",
                       "Use a private ACL and presigned URLs or CloudFront.")
    return None


def wildcard_iam(c: Change) -> Optional[Finding]:
    if c.type not in ("aws_iam_policy", "aws_iam_role_policy", "aws_iam_user_policy") or c.action == "delete":
        return None
    try:
        doc = json.loads(c.state.get("policy") or "{}")
    except json.JSONDecodeError:
        return None
    stmts = doc.get("Statement", [])
    for st in stmts if isinstance(stmts, list) else [stmts]:
        actions = st.get("Action", [])
        resources = st.get("Resource", [])
        actions = [actions] if isinstance(actions, str) else actions
        resources = [resources] if isinstance(resources, str) else resources
        if st.get("Effect") == "Allow" and "*" in actions and "*" in resources:
            return Finding("TF005", "high", c.address, "IAM policy grants full admin (Action * on Resource *)",
                           "Anything using this policy can do anything in the account.",
                           "List only the actions and resources the job needs; start from CloudTrail or IAM Access Analyzer.")
    return None


def db_hygiene(c: Change) -> List[Finding]:
    if c.type not in ("aws_db_instance", "aws_rds_cluster") or c.action in ("delete", "no-op", "read"):
        return []
    s, out = c.state, []
    if s.get("storage_encrypted") is False:
        out.append(Finding("TF004", "medium", c.address, "Database storage is not encrypted",
                           "storage_encrypted = false. Turning it on later forces a replacement.",
                           "Set storage_encrypted = true now, while the database is new."))
    if s.get("deletion_protection") is False:
        out.append(Finding("TF006", "medium", c.address, "Database has no deletion protection",
                           "deletion_protection = false, so one bad apply or console click can delete it.",
                           "Set deletion_protection = true for anything that is not throwaway."))
    return out


CHECKS: List[Callable[[Change], Any]] = [destroys_data, open_ingress, public_bucket, wildcard_iam, db_hygiene]


def check(plan: Plan, cost: Optional[Dict[str, Any]] = None) -> List[Finding]:
    found: List[Finding] = []
    for c in plan.active:
        for rule in CHECKS:
            r = rule(c)
            found += r if isinstance(r, list) else ([r] if r else [])
    if cost and cost["monthly_delta"] > COST_LIMIT:
        top = max(cost["rows"], key=lambda r: r["delta"])
        found.append(Finding("TF007", "medium", "(plan)", f"Cost goes up ${cost['monthly_delta']:,.0f}/month",
                             f"Above the ${COST_LIMIT:,.0f}/month limit; the largest change is {top['address']} "
                             f"(+${top['delta']:,.0f}). Prices are illustrative.",
                             "Get sign-off from the budget owner, or right-size (check CPU and memory use first)."))
    return sorted(found, key=lambda f: (SEVERITY_ORDER[f.severity], f.rule, f.address))


def verdict(findings: List[Finding]) -> str:
    if any(f.severity == "high" for f in findings):
        return "BLOCK"
    if any(f.severity == "medium" for f in findings):
        return "REVIEW"
    return "APPROVE"
