"""Review a Terraform plan and write a pull-request comment.

    terraform plan -out plan.tfplan && terraform show -json plan.tfplan > plan.json
    python review.py plan.json                 # offline reviewer, no API key
    python review.py --live plan.json          # Claude writes the review
    python review.py --demo                    # the three sample plans

Exit code: 0 = APPROVE, 1 = BLOCK, 2 = REVIEW, so CI can stop a risky apply.
"""
import argparse
import sys
from pathlib import Path

from reviewer.agent import run
from reviewer.llm import ClaudeBrain
from reviewer.offline import OfflineReviewer
from reviewer.plan import PlanError, load

EXIT = {"APPROVE": 0, "BLOCK": 1, "REVIEW": 2}

p = argparse.ArgumentParser()
p.add_argument("plans", nargs="*")
p.add_argument("--demo", action="store_true", help="review the sample plans in plans/")
p.add_argument("--live", action="store_true", help="use Claude instead of the offline reviewer")
p.add_argument("--out", default="results", help="folder for the review comments")
p.add_argument("--quiet", action="store_true", help="print only the comment")
a = p.parse_args()

paths = sorted(Path("plans").glob("*.json")) if a.demo or not a.plans else [Path(x) for x in a.plans]
worst = 0
for path in paths:
    try:
        plan = load(path)
    except (PlanError, OSError) as exc:
        sys.exit(f"error: {exc}")
    brain = ClaudeBrain() if a.live else OfflineReviewer()
    print(f"\n=== {path.name} ===")
    r = run(plan, brain, log=(lambda *x, **k: None) if a.quiet else print)
    print("\n" + r["comment"])
    Path(a.out).mkdir(exist_ok=True)
    out = Path(a.out) / f"{path.stem}-review.md"
    out.write_text(r["comment"] + "\n")
    print(f"\n[{r['verdict']}: {r['steps']} steps, {len(r['tools_used'])} tool calls, written to {out}]")
    worst = max(worst, EXIT[r["verdict"]], key=lambda c: (0, 2, 1).index(c))
sys.exit(worst)
