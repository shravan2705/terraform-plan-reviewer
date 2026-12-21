"""An offline stand-in for the model, so the demo runs free and without an API key.

It follows the same procedure the system prompt asks of Claude: summary -> policies and cost (in
parallel) -> inspect every flagged resource (in parallel) -> write the review. Every sentence it
writes is built from tool results. It cannot reason beyond a few known patterns; use --live for that.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List


def _short(v: Any) -> str:
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (dict, list)):
        return "{…}" if isinstance(v, dict) else json.dumps(v)
    return str(v)


class OfflineReviewer:
    label = "Reviewer (offline)"

    def __init__(self):
        self.n = 0

    @staticmethod
    def _results(messages: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Map each tool call to its parsed result: {"plan_summary": {...}, "show_change": {address: {...}}}."""
        calls: Dict[str, Dict[str, Any]] = {}
        out: Dict[str, Any] = {"show_change": {}}
        for m in messages:
            if not isinstance(m["content"], list):
                continue
            for b in m["content"]:
                if b.get("type") == "tool_use":
                    calls[b["id"]] = b
                elif b.get("type") == "tool_result" and not b.get("is_error"):
                    call = calls[b["tool_use_id"]]
                    data = json.loads(b["content"])
                    if call["name"] == "show_change":
                        out["show_change"][call["input"]["address"]] = data
                    else:
                        out[call["name"]] = data
        return out

    def _call(self, name: str, **args) -> Dict[str, Any]:
        self.n += 1
        return {"type": "tool_use", "id": f"toolu_off_{self.n}", "name": name, "input": args}

    def respond(self, system, messages, tools) -> Dict[str, Any]:
        r = self._results(messages)
        if "plan_summary" not in r:
            return {"stop_reason": "tool_use", "content": [
                {"type": "text", "text": "Starting with the shape of the plan."}, self._call("plan_summary")]}
        if "run_policies" not in r:
            return {"stop_reason": "tool_use", "content": [
                {"type": "text", "text": "Running the policies and the cost estimate."},
                self._call("run_policies"), self._call("estimate_cost")]}
        flagged = []
        for f in r["run_policies"]["findings"]:
            if f["address"] != "(plan)" and f["address"] not in flagged:
                flagged.append(f["address"])
        missing = [a for a in flagged if a not in r["show_change"]]
        if missing:
            return {"stop_reason": "tool_use", "content": [
                {"type": "text", "text": f"Inspecting the {len(missing)} flagged resource(s)."}]
                + [self._call("show_change", address=a) for a in missing]}
        return {"stop_reason": "end_turn", "content": [{"type": "text", "text": self._write(r)}]}

    # ---- writing the review from tool results only ----
    def _impact(self, f: Dict[str, Any], ch: Dict[str, Any], same: List[str]) -> str:
        attrs = ch.get("attributes", {})
        parts = []
        if ch.get("action") == "replace":
            name = attrs.get("identifier") or attrs.get("bucket") or attrs.get("name") or ch["address"]
            forced = ", ".join(ch.get("replace_forced_by") or []) or "an attribute change"
            parts.append(f"Applying this **destroys `{name}` and creates a new, empty one**; the replacement is "
                         f"forced by `{forced}`.")
            if attrs.get("skip_final_snapshot") is True:
                parts.append("`skip_final_snapshot = true`, so no final snapshot is taken on the way out.")
            if "TF006" in same:
                parts.append("Deletion protection is off, so nothing stops the destroy.")
        else:
            parts.append(f["detail"])
        changed = [d for d in ch.get("diff", []) if not isinstance(d["after"], (dict, list)) or d["attribute"] != "tags"]
        changed = [d for d in changed if d["attribute"] not in f["detail"]]
        if changed and ch.get("action") != "create":
            parts.append("Changed: " + ", ".join(f"`{d['attribute']}` {_short(d['before'])} → {_short(d['after'])}"
                                                 for d in changed[:4]) + ".")
        if attrs.get("description"):
            parts.append(f"Its description says \"{attrs['description']}\": temporary rules tend to stay.")
        return " ".join(parts)

    def _write(self, r: Dict[str, Any]) -> str:
        pol, cost, summ = r["run_policies"], r["estimate_cost"], r["plan_summary"]
        findings = pol["findings"]
        rules_by_addr: Dict[str, List[str]] = {}
        for f in findings:
            rules_by_addr.setdefault(f["address"], []).append(f["rule"])
        counts = ", ".join(f"{n} {a}" for a, n in summ["counts"].items() if a not in ("no-op", "read"))
        high = [f for f in findings if f["severity"] == "high"]
        med = [f for f in findings if f["severity"] == "medium"]

        if high:
            lead = (f"This plan ({counts}) should not be applied as it stands: {len(high)} change(s) can lose data "
                    f"or expose the account.")
        elif med:
            lead = f"This plan ({counts}) is safe to apply technically, but {len(med)} item(s) need an owner's decision first."
        else:
            lead = f"This plan ({counts}) only makes low-risk changes. No policy findings."
        if any(f["rule"] == "TF001" and "storage_encrypted" in f["detail"] for f in high):
            lead += (" The database change looks like a fix (turning encryption on), but Terraform can only do "
                     "it by replacing the database.")
        out = [lead, ""]

        explained = set()

        def section(title: str, items: List[Dict[str, Any]]):
            if not items:
                return
            out.append(f"### {title}\n")
            for f in items:
                ch = r["show_change"].get(f["address"], {})
                if f["address"] in explained:
                    impact = f["detail"] + " (Same resource as above.)"
                else:
                    impact = self._impact(f, ch, rules_by_addr.get(f["address"], [])) if ch else f["detail"]
                    explained.add(f["address"])
                out.append(f"- **{f['title']}**: `{f['address']}` ({f['rule']})  \n  {impact}  \n  *Fix:* {f['fix']}")
            out.append("")

        section("Must fix before apply", high)
        section("Needs a decision", med)

        if cost["rows"]:
            out.append("### Cost (illustrative prices)\n")
            out.append("| Resource | Before $/mo | After $/mo | Change |\n|---|---:|---:|---:|")
            for row in cost["rows"]:
                out.append(f"| `{row['address']}` | {row['before']:,.0f} | {row['after']:,.0f} | +{row['delta']:,.0f} |"
                           if row["delta"] >= 0 else
                           f"| `{row['address']}` | {row['before']:,.0f} | {row['after']:,.0f} | {row['delta']:,.0f} |")
            out.append(f"| **Total** | | | **{'+' if cost['monthly_delta'] >= 0 else ''}{cost['monthly_delta']:,.0f}** |\n")

        flagged = set(rules_by_addr) | {row["address"] for row in cost["rows"]}
        fine = [c for c in summ["changes"] if c["address"] not in flagged]
        if fine:
            out.append("### Looks fine\n")
            out.extend(f"- `{c['address']}`: {c['action']}" for c in fine)
            out.append("")
        return "\n".join(out).rstrip()
