"""Read the JSON that `terraform show -json plan.tfplan` prints, and turn it into simple Change records."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ACTIONS = {("no-op",): "no-op", ("read",): "read", ("create",): "create", ("update",): "update",
           ("delete",): "delete", ("delete", "create"): "replace", ("create", "delete"): "replace"}


class PlanError(ValueError):
    pass


@dataclass
class Change:
    address: str
    type: str
    action: str                      # create | update | delete | replace | no-op | read
    before: Dict[str, Any] = field(default_factory=dict)
    after: Dict[str, Any] = field(default_factory=dict)
    replace_paths: List[List[str]] = field(default_factory=list)

    @property
    def state(self) -> Dict[str, Any]:
        """The attributes that will exist after apply (or the old ones for a delete)."""
        return self.after if self.action != "delete" else self.before

    def diff(self) -> List[Tuple[str, Any, Any]]:
        keys = sorted(set(self.before) | set(self.after))
        return [(k, self.before.get(k), self.after.get(k)) for k in keys if self.before.get(k) != self.after.get(k)]


@dataclass
class Plan:
    terraform_version: str
    changes: List[Change]

    def get(self, address: str) -> Optional[Change]:
        return next((c for c in self.changes if c.address == address), None)

    @property
    def active(self) -> List[Change]:
        return [c for c in self.changes if c.action not in ("no-op", "read")]


def parse(data: Dict[str, Any]) -> Plan:
    if "resource_changes" not in data:
        raise PlanError("not a plan: no resource_changes (use `terraform show -json plan.tfplan`)")
    changes = []
    for rc in data["resource_changes"]:
        ch = rc.get("change", {})
        actions = tuple(ch.get("actions", []))
        if actions not in ACTIONS:
            raise PlanError(f"{rc.get('address')}: unknown actions {list(actions)}")
        changes.append(Change(rc["address"], rc["type"], ACTIONS[actions], ch.get("before") or {},
                              ch.get("after") or {}, ch.get("replace_paths") or []))
    return Plan(data.get("terraform_version", "?"), changes)


def load(path) -> Plan:
    try:
        return parse(json.loads(Path(path).read_text()))
    except json.JSONDecodeError as exc:
        raise PlanError(f"{path} is not JSON: {exc}") from None


def summary(plan: Plan) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    for c in plan.changes:
        counts[c.action] = counts.get(c.action, 0) + 1
    return {"terraform_version": plan.terraform_version, "counts": counts,
            "changes": [{"address": c.address, "action": c.action} for c in plan.active]}
