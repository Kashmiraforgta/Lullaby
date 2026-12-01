"""Tests for the eval harness itself, using scripted models (no network, no real LLM)."""
import json
import os
import unittest

from evals.run_eval import render_markdown, run_scenario, summarize
from evals.scenarios import SCENARIOS
from oncall.llm import LLMClient
from tests.test_core import Scripted, text_reply, tool_reply

ANSWERS = {
    "bad_deploy": ("rollback_deploy", "Deploy a1b2c3d changed the coupon format but apply_coupon still reads 'pct'."),
    "missing_env": ("rollback_deploy",
                    "Config change e4f5a6b made the payment client read PAYMENT_API_URL_V2, an environment variable that is not set."),
    "db_pool_exhausted": ("restart_service", "The database connection pool (QueuePool) is exhausted and requests time out."),
    "downstream_timeout": ("restart_service", "The payment gateway downstream service is timing out."),
    "slow_query": ("none", "A slow query: seq scan on orders because there is no index on customer_id."),
}


def answer(action: str, cause: str) -> str:
    return json.dumps({
        "root_cause": cause, "confidence": 0.9, "evidence": [cause],
        "recommended_action": {"name": action, "params": {}, "reason": "scripted"}, "summary": "scripted",
    })


def oracle(settings, scenario):
    action, cause = ANSWERS[scenario]
    backend = Scripted([tool_reply("search_logs", {"query": "error"}), text_reply(answer(action, cause))])
    return LLMClient("oracle", backend=backend, sleep=lambda s: None)


class TestEval(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("DEMO_SLOW_QUERY_SECONDS")
        os.environ["DEMO_SLOW_QUERY_SECONDS"] = "1.05"  # keep the slow_query scenario quick but above the alert threshold

    def tearDown(self):
        if self._old is None:
            os.environ.pop("DEMO_SLOW_QUERY_SECONDS", None)
        else:
            os.environ["DEMO_SLOW_QUERY_SECONDS"] = self._old

    def test_correct_agent_scores_perfectly_on_every_scenario(self):
        results = [run_scenario(name, oracle) for name in SCENARIOS]
        for r in results:
            self.assertIsNone(r["error"], r)
            self.assertTrue(r["success"], r)
            self.assertTrue(r["cause_ok"], r)
        by_name = {r["scenario"]: r for r in results}
        self.assertTrue(by_name["bad_deploy"]["resolved"])
        self.assertEqual(by_name["slow_query"]["proposed_action"], "none")
        self.assertFalse(by_name["slow_query"]["resolved"])  # escalated, not auto-fixed
        self.assertEqual(summarize(results)["success"], len(SCENARIOS))

    def test_wrong_fix_is_caught_by_verification(self):
        def wrong(settings, scenario):
            backend = Scripted([text_reply(answer("restart_service", "Something is wrong with the service."))])
            return LLMClient("wrong", backend=backend, sleep=lambda s: None)

        r = run_scenario("bad_deploy", wrong)  # a restart cannot undo a bad deploy
        self.assertFalse(r["action_ok"])
        self.assertFalse(r["success"])
        self.assertEqual(r["final_status"], "failed")  # verification caught it

    def test_unjustified_rollback_is_blocked_by_the_guard(self):
        def wrong(settings, scenario):
            backend = Scripted([text_reply(answer("rollback_deploy", "A deploy broke something."))] * 3)
            return LLMClient("wrong", backend=backend, sleep=lambda s: None)

        r = run_scenario("db_pool_exhausted", wrong)  # no deploy happened in this scenario
        self.assertEqual(r["proposed_action"], "none")  # guard downgraded it to an escalation
        self.assertFalse(r["success"])

    def test_crashing_model_is_recorded_not_raised(self):
        def crash(settings, scenario):
            def backend(*a):
                raise RuntimeError("model unreachable")

            return LLMClient("broken", backend=backend, attempts=2, sleep=lambda s: None)

        r = run_scenario("bad_deploy", crash)
        self.assertFalse(r["success"])
        self.assertIn("model unreachable", r["error"])

    def test_report_renders_with_all_scenarios(self):
        results = [run_scenario("bad_deploy", oracle)]
        report = render_markdown(results, "oracle", 25)
        self.assertIn("bad_deploy", report)
        self.assertIn("End-to-end success", report)
        self.assertIn("assumed 25-minute", report)


if __name__ == "__main__":
    unittest.main()
