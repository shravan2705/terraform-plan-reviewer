# terraform-plan-reviewer: an AI reviewer for infrastructure changes

[![ci](https://github.com/shravan2705/terraform-plan-reviewer/actions/workflows/ci.yml/badge.svg)](https://github.com/shravan2705/terraform-plan-reviewer/actions/workflows/ci.yml)

`terraform plan` tells you *what* will change. It does not tell you that flipping
`storage_encrypted = true` will **destroy your production database**, or that the "temporary" SSH rule
opens port 22 to the whole internet.

This agent reads the plan, runs **policy-as-code rules**, estimates the **cost change**, inspects every
flagged resource, and writes a **pull-request comment** that explains what will actually happen and how to
make the change safely. Its exit code can stop the apply in CI.

<picture>
  <source media="(prefers-color-scheme: dark) and (max-width: 600px)" srcset="docs/flow-dark-narrow.svg">
  <source media="(max-width: 600px)" srcset="docs/flow-light-narrow.svg">
  <source media="(prefers-color-scheme: dark)" srcset="docs/flow-dark.svg">
  <img src="docs/flow-light.svg" width="100%" alt="A plan JSON file goes to the reviewer agent, which calls read-only tools. Policy rules, not the model, set the verdict. Approved plans continue to a pull request comment and apply; high-severity findings block the pipeline.">
</picture>

Python standard library only. Runs offline with no API key, using a scripted stand-in for the model.
Add `--live` to have Claude write the review.

---

## Quick start

You need Python 3.9 or newer. Nothing to install for the offline mode.

```bash
git clone https://github.com/shravan2705/terraform-plan-reviewer
cd terraform-plan-reviewer

python3 review.py --demo                       # review the 3 sample plans
python3 review.py plans/risky-db-and-network.json
python3 -m unittest discover -s tests -v       # 12 tests
```

On your own infrastructure:

```bash
terraform plan -out plan.tfplan
terraform show -json plan.tfplan > plan.json
python3 review.py plan.json            # offline reviewer

pip install -r requirements.txt        # the anthropic SDK, only needed for --live
ant auth login                         # or: export ANTHROPIC_API_KEY=...  (ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)
python3 review.py --live plan.json     # Claude writes the review
```

The exit code is the verdict, so a non-zero exit on the sample plans is expected.

The sample plans in `plans/` are **made up** (example bucket names, fake IDs). Nothing points at a real account.

## Real output

`python3 review.py plans/risky-db-and-network.json`: the agent's tool calls, then the comment it writes (shortened; the full one is in `results/`).

```text
=== risky-db-and-network.json ===
  -> plan_summary()
  <- {"terraform_version": "1.9.5", "counts": {"replace": 1, "create": 3, "update": 2}, ...
  -> run_policies()
  <- {"verdict": "BLOCK", "findings": [{"rule": "TF001", "severity": "high", ...
  -> estimate_cost()
  <- {"rows": [], "monthly_delta": 0, "unpriced": [], "note": "illustrative prices, not quotes"}
  -> show_change(aws_db_instance.orders)
  -> show_change(aws_security_group_rule.bastion_ssh)
  -> show_change(aws_s3_bucket_public_access_block.reports)
  -> show_change(aws_iam_policy.ci_deploy)
```

> ## Terraform plan review: ⛔ BLOCK
>
> Policy verdict (decided by rules, not by the model): **BLOCK**, 4 high and 1 medium findings.
>
> This plan (1 replace, 3 create, 2 update) should not be applied as it stands: 4 change(s) can lose data or
> expose the account. The database change looks like a fix (turning encryption on), but Terraform can only do
> it by replacing the database.
>
> ### Must fix before apply
>
> - **Stateful resource will be replaced**: `aws_db_instance.orders` (TF001)
>   Applying this **destroys `orders-db` and creates a new, empty one**; the replacement is forced by
>   `storage_encrypted`. `skip_final_snapshot = true`, so no final snapshot is taken on the way out.
>   Deletion protection is off, so nothing stops the destroy.
>   *Fix:* Take a snapshot first and migrate (for encryption: copy the snapshot with encryption on, restore it
>   as a new instance, switch over). Add `lifecycle { prevent_destroy = true }`.
> - **Ingress from the whole internet on port 22**: `aws_security_group_rule.bastion_ssh` (TF002)
>   0.0.0.0/0 can reach port 22 (tcp). Its description says "temp ssh for debugging": temporary rules tend to stay.
>   *Fix:* Restrict cidr_blocks to a known range or VPN, or use SSM Session Manager instead of SSH.
> - **S3 public access protection turned off**: `aws_s3_bucket_public_access_block.reports` (TF003)
> - **IAM policy grants full admin (Action * on Resource *)**: `aws_iam_policy.ci_deploy` (TF005)
>
> ### Looks fine
>
> - `aws_security_group_rule.web_https`: create
> - `aws_instance.api`: update

All three sample plans:

| Plan | What's in it | Verdict | Exit code |
|---|---|---|---|
| `safe-tag-update` | tag changes, a new CloudWatch alarm | ✅ APPROVE | 0 |
| `risky-db-and-network` | DB replaced to enable encryption, SSH open to the world, S3 public access off, admin IAM policy | ⛔ BLOCK | 1 |
| `scale-up-workers` | 3 workers m5.large → m5.4xlarge, a NAT gateway, an unencrypted new DB | ⚠️ REVIEW, +$1,934/month | 2 |

## The design idea: rules decide, the model explains

Letting an LLM decide whether an infrastructure change is safe is a bad idea: it can be talked out of a
finding, or miss one. So the work is split:

| Part | Done by | Why |
|---|---|---|
| Is this plan safe? (the verdict) | **Policy rules** in `reviewer/policies.py` | Same answer every time; auditable; testable |
| What will actually happen, how findings connect, how to fix it safely | **The model** | Needs reading and judgment |
| Final verdict in the comment | **The harness**, after the loop | Even a model that skips the policies or says "LGTM" cannot approve a blocked plan (there is a test for that) |

The agent's tools are read-only: it can inspect the plan, never apply it.

## Policies

| Rule | Severity | Catches |
|---|---|---|
| TF001 | high | A stateful resource (RDS, S3, DynamoDB, EBS, EFS, ElastiCache) is deleted or **replaced** |
| TF002 | high | Ingress from `0.0.0.0/0` or `::/0` on anything other than 80/443 |
| TF003 | high | S3 public access block turned off, or a public bucket ACL |
| TF005 | high | IAM policy with `Action: *` on `Resource: *` |
| TF004 | medium | Database storage not encrypted |
| TF006 | medium | Database without deletion protection |
| TF007 | medium | Monthly cost increase above $500 |

**high** → BLOCK, **medium** → REVIEW, none → APPROVE. Add a rule by writing a function that takes a
`Change` and returns a `Finding`, then adding it to `CHECKS`.

Cost uses a small table of **illustrative** prices (`reviewer/cost.py`) so the demo is self-contained.
For real numbers, feed in your own price list or the output of a tool like Infracost.

## Use it in CI

```yaml
# .github/workflows/plan-review.yml (sketch)
- run: terraform plan -out plan.tfplan && terraform show -json plan.tfplan > plan.json
- run: python3 review.py plan.json --quiet     # exit 1 on BLOCK fails the job
- uses: marocchino/sticky-pull-request-comment@v2
  with:
    path: results/plan-review.md
```

Exit codes: `0` APPROVE, `1` BLOCK, `2` REVIEW (treat as "needs an approver").

## Security view

How this project maps to the [OWASP Top 10 for Agentic Applications](https://genai.owasp.org/resource/owasp-top-10-for-agentic-applications-for-2026/), including what it does **not** cover.

| Risk | Control in this repo | Proof | Not covered |
|---|---|---|---|
| **ASI02 Tool Misuse** | Every tool is read-only, so the agent can inspect a plan but never apply it | `reviewer/tools.py` has no apply tool | Anything that runs after your CI job passes |
| **ASI09 Human-Agent Trust Exploitation** | Rules set the verdict after the model finishes, so a persuasive "looks good" changes nothing | `test_model_cannot_approve_a_blocked_plan` | Text inside a plan can still mislead the written explanation |

## Project layout

```
reviewer/
  plan.py       parse `terraform show -json` output into Change records (create/update/delete/replace)
  policies.py   the rules and the verdict
  cost.py       monthly cost delta (illustrative prices)
  tools.py      plan_summary, show_change, run_policies, estimate_cost (read-only)
  agent.py      the tool loop; the harness adds the verdict after it
  offline.py    scripted stand-in for the model (no API key)
  llm.py        Claude (claude-opus-5-5, adaptive thinking)
review.py       CLI: writes results/<plan>-review.md, exit code = verdict
plans/          three made-up sample plans
tests/          12 tests, including a mocked Claude API round trip
```

## Limits

- The offline reviewer only knows the patterns above; `--live` handles anything the plan contains.
- Only AWS resource types are covered by the sample rules. The structure works for any provider.
- Modules, `for_each` and `count` all appear in plan JSON as plain addresses, so they work, but values that
  are `(known after apply)` cannot be checked until apply time.

## License

MIT
