"""The review loop. The model investigates the plan and writes the review; the policies decide.

The harness runs the policies itself after the loop, so the verdict in the final comment never
depends on what the model wrote, even if it skipped run_policies or argued for approval.
"""
from __future__ import annotations

from typing import Any, Dict, List

from . import cost, policies
from .plan import Plan
from .tools import TOOLS, ToolError, execute

SYSTEM = """You are a senior platform engineer reviewing a Terraform plan before it is applied to production.

How to work:
- Start with plan_summary, then run_policies and estimate_cost.
- For every high or medium finding, call show_change on that resource and explain, in plain words, what will
  actually happen when this plan is applied (for example: a replace means the old database is destroyed).
- Point out when findings are connected, and say what is safe in the plan as well.
- The policy verdict is final. Never tell the author the plan is fine if the verdict is BLOCK or REVIEW.
- Never invent attributes or numbers: use only what the tools return.

Write the review as a pull-request comment in markdown: a 2-3 sentence summary, then "Must fix" (high),
"Needs a decision" (medium) and "Looks fine" sections. Under each finding give the impact and the safe fix."""

ICON = {"BLOCK": "⛔ BLOCK", "REVIEW": "⚠️ REVIEW", "APPROVE": "✅ APPROVE"}


def run(plan: Plan, brain, max_steps: int = 8, log=print) -> Dict[str, Any]:
    messages: List[Dict[str, Any]] = [{"role": "user", "content": "Review this Terraform plan."}]
    used: List[str] = []
    text = "[stopped: too many steps]"
    for step in range(1, max_steps + 1):
        reply = brain.respond(SYSTEM, messages, TOOLS)
        messages.append({"role": "assistant", "content": reply["content"]})
        calls = [b for b in reply["content"] if b["type"] == "tool_use"]
        if reply["stop_reason"] != "tool_use":
            text = "\n".join(b["text"] for b in reply["content"] if b["type"] == "text").strip()
            break
        results = []
        for c in calls:
            used.append(c["name"])
            arg = c["input"].get("address", "")
            log(f"  -> {c['name']}({arg})")
            try:
                out, err = execute(plan, c["name"], c["input"]), False
            except ToolError as exc:
                out, err = f"Error: {exc}", True
            log(f"  <- {'ERROR ' if err else ''}{out[:100]}{'...' if len(out) > 100 else ''}")
            results.append({"type": "tool_result", "tool_use_id": c["id"], "content": out, "is_error": err})
        messages.append({"role": "user", "content": results})

    # The verdict is computed here, by code, independently of the model.
    findings = policies.check(plan, cost.estimate(plan))
    decision = policies.verdict(findings)
    high = sum(f.severity == "high" for f in findings)
    medium = sum(f.severity == "medium" for f in findings)
    header = (f"## Terraform plan review: {ICON[decision]}\n\n"
              f"Policy verdict (decided by rules, not by the model): **{decision}**, "
              f"{high} high and {medium} medium finding{'s' if high + medium != 1 else ''}.\n")
    if "run_policies" not in used:
        header += "\n> Note: the reviewer did not run the policies; the verdict above was added by the harness.\n"
    return {"verdict": decision, "findings": findings, "comment": header + "\n" + text,
            "steps": step, "tools_used": used, "messages": messages}
