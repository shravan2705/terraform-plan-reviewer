import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from reviewer import cost, policies
from reviewer.agent import run
from reviewer.llm import ClaudeBrain
from reviewer.offline import OfflineReviewer
from reviewer.plan import Change, Plan, PlanError, load, parse
from reviewer.tools import ToolError, execute

ROOT = Path(__file__).resolve().parent.parent
PLANS = ROOT / "plans"
quiet = lambda *a, **k: None


def one(rtype, action, after, before=None, address=None):
    return Plan("1.9.5", [Change(address or f"{rtype}.x", rtype, action, before or {}, after)])


def rules(plan):
    return [f.rule for f in policies.check(plan, cost.estimate(plan))]


class PlanTest(unittest.TestCase):
    def test_replace_and_counts(self):
        p = load(PLANS / "risky-db-and-network.json")
        db = p.get("aws_db_instance.orders")
        self.assertEqual(db.action, "replace")
        self.assertEqual(db.diff(), [("storage_encrypted", False, True)])
        self.assertNotIn("no-op", [c.action for c in load(PLANS / "safe-tag-update.json").active])

    def test_bad_input(self):
        with self.assertRaisesRegex(PlanError, "resource_changes"):
            parse({"format_version": "1.2"})
        with self.assertRaisesRegex(PlanError, "unknown actions"):
            parse({"resource_changes": [{"address": "a.b", "type": "a", "change": {"actions": ["explode"]}}]})


class PolicyTest(unittest.TestCase):
    def test_sample_verdicts(self):
        want = {"safe-tag-update": "APPROVE", "risky-db-and-network": "BLOCK", "scale-up-workers": "REVIEW"}
        for name, verdict in want.items():
            p = load(PLANS / f"{name}.json")
            self.assertEqual(policies.verdict(policies.check(p, cost.estimate(p))), verdict, name)

    def test_ingress(self):
        rule = {"type": "ingress", "protocol": "tcp", "cidr_blocks": ["0.0.0.0/0"]}
        self.assertEqual(rules(one("aws_security_group_rule", "create", dict(rule, from_port=22, to_port=22))), ["TF002"])
        self.assertEqual(rules(one("aws_security_group_rule", "create", dict(rule, from_port=443, to_port=443))), [])
        self.assertEqual(rules(one("aws_security_group_rule", "create", dict(rule, from_port=0, to_port=65535))), ["TF002"])
        private = dict(rule, from_port=22, to_port=22, cidr_blocks=["10.0.0.0/8"])
        self.assertEqual(rules(one("aws_security_group_rule", "create", private)), [])
        inline = {"ingress": [{"from_port": 5432, "to_port": 5432, "ipv6_cidr_blocks": ["::/0"]}]}
        self.assertEqual(rules(one("aws_security_group", "update", inline)), ["TF002"])

    def test_iam_wildcard(self):
        def pol(action, resource="*"):
            return {"policy": json.dumps({"Statement": [{"Effect": "Allow", "Action": action, "Resource": resource}]})}
        self.assertEqual(rules(one("aws_iam_policy", "create", pol(["s3:GetObject", "*"]))), ["TF005"])
        self.assertEqual(rules(one("aws_iam_policy", "create", pol("s3:*"))), [])
        self.assertEqual(rules(one("aws_iam_policy", "create", pol("*", "arn:aws:s3:::one-bucket/*"))), [])

    def test_stateful_delete_but_not_stateless(self):
        self.assertEqual(rules(one("aws_dynamodb_table", "delete", {}, before={"name": "t"})), ["TF001"])
        self.assertEqual(rules(one("aws_instance", "replace", {"instance_type": "t3.micro"},
                                   before={"instance_type": "t3.micro"})), [])

    def test_cost_limit(self):
        p = load(PLANS / "scale-up-workers.json")
        est = cost.estimate(p)
        self.assertEqual(est["monthly_delta"], 1934.5)
        self.assertEqual(len(est["rows"]), 5)
        self.assertIn("TF007", rules(p))


class AgentTest(unittest.TestCase):
    def test_offline_review_covers_every_high_finding(self):
        p = load(PLANS / "risky-db-and-network.json")
        r = run(p, OfflineReviewer(), log=quiet)
        self.assertEqual(r["verdict"], "BLOCK")
        for f in r["findings"]:
            self.assertIn(f.address, r["comment"])
        self.assertIn("destroys `orders-db`", r["comment"])
        self.assertIn("no final snapshot", r["comment"])
        self.assertEqual(r["tools_used"].count("show_change"), 4)

    def test_model_cannot_approve_a_blocked_plan(self):
        class Optimist:
            label = "optimist"

            def respond(self, system, messages, tools):
                return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "LGTM, APPROVE."}]}

        r = run(load(PLANS / "risky-db-and-network.json"), Optimist(), log=quiet)
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertTrue(r["comment"].startswith("## Terraform plan review: ⛔ BLOCK"))
        self.assertIn("did not run the policies", r["comment"])

    def test_bad_address_is_a_tool_error(self):
        with self.assertRaisesRegex(ToolError, "plan_summary"):
            execute(load(PLANS / "safe-tag-update.json"), "show_change", {"address": "aws_instance.nope"})

    def test_cli_exit_codes(self):
        for name, code in [("safe-tag-update", 0), ("risky-db-and-network", 1), ("scale-up-workers", 2)]:
            with tempfile.TemporaryDirectory() as out:
                res = subprocess.run([sys.executable, "review.py", f"plans/{name}.json", "--quiet", "--out", out],
                                     cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(res.returncode, code, res.stderr)


class LiveShapeTest(unittest.TestCase):
    def test_tool_loop_against_mock_api(self):
        try:
            import anthropic
        except ImportError:
            self.skipTest("anthropic not installed")
        try:
            import httpx2 as httpx     # anthropic 1.0 and later
        except ImportError:
            import httpx               # anthropic 0.x, the last to support Python 3.9
        sent = []
        replies = [
            {"stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "run_policies", "input": {}},
                {"type": "tool_use", "id": "toolu_2", "name": "show_change", "input": {"address": "nope"}}]},
            {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Do not apply: the DB is replaced."}]},
        ]

        def handler(req):
            sent.append(json.loads(req.content))
            body = {"id": "m", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                    "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}, **replies[len(sent) - 1]}
            return httpx.Response(200, json=body)

        client = anthropic.Anthropic(api_key="t", http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        r = run(load(PLANS / "risky-db-and-network.json"), ClaudeBrain(client=client), log=quiet)
        self.assertEqual(r["verdict"], "BLOCK")
        self.assertIn("Do not apply", r["comment"])
        self.assertEqual(sent[0]["model"], "claude-opus-5-5")
        results = sent[1]["messages"][2]["content"]
        self.assertEqual([x["is_error"] for x in results], [False, True])
        self.assertIn('"verdict": "BLOCK"', results[0]["content"])


if __name__ == "__main__":
    unittest.main()
