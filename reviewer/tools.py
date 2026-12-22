"""The reviewer's tools. All read-only: the agent can look at the plan, never apply it."""
from __future__ import annotations

import json
from typing import Any, Dict, List

from . import cost, policies
from .plan import Plan, summary

TOOLS: List[Dict[str, Any]] = [
    {"name": "plan_summary", "description": "Counts of creates/updates/deletes/replaces and the list of changed resources.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "show_change",
     "description": ("Show one resource change: action, the attributes that differ (before -> after), what forces a "
                     "replacement, and the full attributes after apply."),
     "input_schema": {"type": "object", "properties": {"address": {"type": "string"}}, "required": ["address"]}},
    {"name": "run_policies",
     "description": "Run the policy-as-code rules. Their verdict (APPROVE / REVIEW / BLOCK) is final; you cannot change it.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "estimate_cost", "description": "Monthly cost change per resource (illustrative prices).",
     "input_schema": {"type": "object", "properties": {}}},
]


class ToolError(Exception):
    pass


def execute(plan: Plan, name: str, args: Dict[str, Any]) -> str:
    if name == "plan_summary":
        return json.dumps(summary(plan))
    if name == "show_change":
        c = plan.get(args.get("address", ""))
        if c is None:
            raise ToolError(f"no resource {args.get('address')!r} in this plan; call plan_summary for the addresses")
        return json.dumps({"address": c.address, "type": c.type, "action": c.action,
                           "diff": [{"attribute": k, "before": b, "after": a} for k, b, a in c.diff()],
                           "replace_forced_by": [".".join(map(str, p)) for p in c.replace_paths],
                           "attributes": c.state}, default=str)
    if name == "run_policies":
        found = policies.check(plan, cost.estimate(plan))
        return json.dumps({"verdict": policies.verdict(found), "findings": [f.to_dict() for f in found]})
    if name == "estimate_cost":
        return json.dumps(cost.estimate(plan))
    raise ToolError(f"unknown tool {name}")
