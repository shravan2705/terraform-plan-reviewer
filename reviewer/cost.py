"""Monthly cost delta of a plan.

The prices below are ILLUSTRATIVE round numbers for the demo, not quotes. Swap in your own price
list (or a tool such as Infracost) for real numbers; the review logic does not change.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from .plan import Change, Plan

HOURS = 730
HOURLY = {  # illustrative USD per hour
    "t3.micro": 0.01, "t3.medium": 0.04, "m5.large": 0.10, "m5.xlarge": 0.20,
    "m5.2xlarge": 0.40, "m5.4xlarge": 0.80, "db.r6g.large": 0.25, "db.r6g.xlarge": 0.50,
}
FIXED = {"aws_nat_gateway": 0.05}   # per hour, before data processing
SIZE_KEY = {"aws_instance": "instance_type", "aws_db_instance": "instance_class"}


def monthly(rtype: str, attrs: Dict[str, Any]) -> Optional[float]:
    if not attrs:
        return 0.0
    if rtype in FIXED:
        return round(FIXED[rtype] * HOURS, 2)
    key = SIZE_KEY.get(rtype)
    if key is None:
        return None                       # not priced (most resources cost nothing on their own)
    rate = HOURLY.get(attrs.get(key, ""))
    return None if rate is None else round(rate * HOURS, 2)


def estimate(plan: Plan) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    unpriced = []
    for c in plan.active:
        before = monthly(c.type, c.before if c.action != "create" else {})
        after = monthly(c.type, c.after if c.action != "delete" else {})
        if before is None or after is None:
            if c.type in SIZE_KEY:
                unpriced.append(c.address)
            continue
        if before != after:
            rows.append({"address": c.address, "before": before, "after": after, "delta": round(after - before, 2)})
    return {"rows": rows, "monthly_delta": round(sum(r["delta"] for r in rows), 2), "unpriced": unpriced,
            "note": "illustrative prices, not quotes"}
