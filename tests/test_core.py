"""Offline tests: no network, no LLM, no FastAPI needed.  Run from the project root:  python -m unittest -v"""
import json
import os
import tempfile
import unittest

from demo_app import failures
from demo_app.traffic import generate_direct
from oncall import actions, alerts
from oncall.agent import investigate, parse_diagnosis
from oncall.config import get_settings
from oncall.llm import LLMClient, LLMReply, ToolCall
from oncall.metrics import window_stats
from oncall.redact import redact
from oncall.retry import call_with_retry
from oncall.store import AWAITING, DIAGNOSED, FAILED, OPEN, REMEDIATING, RESOLVED, Store
from oncall.tools import ToolContext, execute_tool
from oncall.worker import run_once

ALERT = {"service": "checkout", "alertname": "HighErrorRate", "severity": "critical", "summary": "5xx spike"}


def final_json(action="rollback_deploy", confidence=0.9):
    return json.dumps({
        "root_cause": "Deploy a1b2c3d changed the coupon format; apply_coupon still reads 'pct'.",
        "confidence": confidence,
        "evidence": ["KeyError: 'pct' in apply_coupon", "deploy a1b2c3d shipped minutes before errors began"],
        "recommended_action": {"name": action, "params": {}, "reason": "errors began right after the deploy"},
        "summary": "Bad deploy broke coupons.",
    })


class Scripted:
    """Backend that replays canned replies and records what it was asked."""

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, messages, tools, model, timeout):
        self.calls.append({"model": model, "n_messages": len(messages), "tools": tools})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def tool_reply(name, args, call_id="c1"):
    return LLMReply(content=None, tool_calls=[ToolCall(call_id, name, args)])


def text_reply(text):
    return LLMReply(content=text)


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old = {k: os.environ.get(k) for k in ("ONCALL_DATA_DIR", "ONCALL_CODE_DIRS")}
        os.environ["ONCALL_DATA_DIR"] = self._tmp.name
        os.environ.pop("ONCALL_CODE_DIRS", None)
        self.settings = get_settings()
        self.store = Store(self.settings.db_path)

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def llm(self, replies, **kw):
        return LLMClient("test-model", backend=Scripted(replies), sleep=lambda s: None, **kw)


class TestRedactRetryAlerts(unittest.TestCase):
    def test_redacts_secrets_and_pii(self):
        text = ('api_key=sk-abcdefghijklmnopqrstuvwx password: "hunter2" Authorization: Bearer abcdefgh12345678 '
                "postgres://admin:s3cret@db.internal/app contact bob@example.com")
        out = redact(text)
        for leaked in ("abcdefghijklmnopqrstuvwx", "hunter2", "abcdefgh12345678", "s3cret", "bob@example.com"):
            self.assertNotIn(leaked, out)
        self.assertIn("db.internal", out)

    def test_redact_leaves_normal_text(self):
        self.assertEqual(redact("KeyError: 'pct' in apply_coupon"), "KeyError: 'pct' in apply_coupon")

    def test_retry_succeeds_after_failures(self):
        calls, sleeps = [], []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise ConnectionError("boom")
            return "ok"

        self.assertEqual(call_with_retry(flaky, attempts=3, sleep=sleeps.append), "ok")
        self.assertEqual(len(sleeps), 2)

    def test_retry_gives_up(self):
        with self.assertRaises(ConnectionError):
            call_with_retry(lambda: (_ for _ in ()).throw(ConnectionError("x")), attempts=2, sleep=lambda s: None)

    def test_alertmanager_format(self):
        payload = {"alerts": [
            {"status": "firing", "fingerprint": "f1", "startsAt": "t1",
             "labels": {"alertname": "HighErrorRate", "service": "checkout", "severity": "critical"},
             "annotations": {"summary": "bad"}},
            {"status": "resolved", "labels": {"alertname": "Old", "service": "checkout"}},
        ]}
        out = alerts.normalize(payload)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["alert_id"], "f1:t1")
        self.assertEqual(out[0]["severity"], "critical")

    def test_alert_validation(self):
        with self.assertRaises(ValueError):
            alerts.normalize({"alertname": "x"})
        with self.assertRaises(ValueError):
            alerts.normalize(["not", "an", "object"])
        self.assertEqual(alerts.normalize({"service": "s", "alertname": "a", "severity": "weird"})[0]["severity"], "warning")


class TestStore(Base):
    def test_same_alert_twice_is_one_incident(self):
        a = dict(ALERT, alert_id="a1")
        first = self.store.ingest_alert(a)
        second = self.store.ingest_alert(a)
        self.assertEqual(first, (1, True))
        self.assertEqual(second, (1, False))
        self.assertEqual(len(self.store.list_incidents()), 1)

    def test_new_alert_same_fingerprint_is_deduped_into_active_incident(self):
        self.store.ingest_alert(dict(ALERT, alert_id="a1"))
        iid, created = self.store.ingest_alert(dict(ALERT, alert_id="a2", summary="still failing"))
        self.assertEqual((iid, created), (1, False))
        self.assertIn("alert_deduped", [e["kind"] for e in self.store.events(1)])

    def test_alert_after_resolution_opens_new_incident(self):
        self.store.ingest_alert(dict(ALERT, alert_id="a1"))
        self.store.transition(1, OPEN, RESOLVED)
        self.assertEqual(self.store.ingest_alert(dict(ALERT, alert_id="a2")), (2, True))

    def test_claim_is_exclusive(self):
        self.store.ingest_alert(ALERT)
        self.assertIsNotNone(self.store.claim_next())
        self.assertIsNone(self.store.claim_next())

    def test_critical_is_claimed_first(self):
        self.store.ingest_alert({"service": "a", "alertname": "Low", "severity": "info"})
        self.store.ingest_alert({"service": "b", "alertname": "High", "severity": "critical"})
        self.assertEqual(self.store.claim_next()["alertname"], "High")

    def test_failure_backoff_then_escalation(self):
        self.store.ingest_alert(ALERT, now=1000)
        self.store.claim_next(now=1000)
        self.assertEqual(self.store.record_failure(1, "llm down", 3, now=1000), OPEN)
        self.assertIsNone(self.store.claim_next(now=1001))  # backing off
        self.store.claim_next(now=1100)
        self.assertEqual(self.store.record_failure(1, "llm down", 3, now=1100), OPEN)
        self.store.claim_next(now=1300)
        self.assertEqual(self.store.record_failure(1, "llm down", 3, now=1300), FAILED)
        self.assertIn("escalated_to_human", [e["kind"] for e in self.store.events(1)])

    def test_stale_investigation_is_requeued(self):
        self.store.ingest_alert(ALERT, now=1000)
        self.store.claim_next(now=1000)
        self.assertEqual(self.store.requeue_stale(300, 3, now=1400), 1)
        self.assertEqual(self.store.get_incident(1)["status"], OPEN)

    def test_transition_is_compare_and_set(self):
        self.store.ingest_alert(ALERT)
        self.assertTrue(self.store.transition(1, OPEN, DIAGNOSED))
        self.assertFalse(self.store.transition(1, OPEN, DIAGNOSED))

    def test_search_similar_finds_resolved_incident(self):
        self.store.ingest_alert(ALERT)
        inc = self.store.claim_next()
        self.store.set_diagnosis(inc["id"], {"root_cause": "coupon format changed by deploy"},
                                 {"name": "rollback_deploy"})
        self.store.transition(1, AWAITING, REMEDIATING)
        self.store.transition(1, REMEDIATING, RESOLVED)
        hits = self.store.search_similar("coupon KeyError after deploy")
        self.assertEqual(hits[0]["action"], "rollback_deploy")
        self.assertEqual(self.store.search_similar("totally unrelated words here"), [])


class TestTools(Base):
    def setUp(self):
        super().setUp()
        self.ctx = ToolContext(self.settings, self.store)

    def test_read_file_allows_code_and_blocks_everything_else(self):
        ok = execute_tool(self.ctx, "read_file", {"path": "demo_app/service.py", "start": 1, "end": 5})
        self.assertIn("Framework-free", ok)
        for bad in ("../.env", "/etc/passwd", "oncall/config.py", "demo_app/../oncall/store.py"):
            self.assertIn("ERROR", execute_tool(self.ctx, "read_file", {"path": bad}), bad)

    def test_unknown_tool_and_bad_args_do_not_raise(self):
        self.assertIn("unknown tool", execute_tool(self.ctx, "rm_rf", {}))
        self.assertIn("bad arguments", execute_tool(self.ctx, "search_logs", {"nonsense": 1}))
        self.assertIn("must be a JSON object", execute_tool(self.ctx, "search_logs", "oops"))

    def test_string_numbers_from_small_models_are_coerced(self):
        self.assertNotIn("ERROR", execute_tool(self.ctx, "query_metrics", {"minutes": "15", "bucket_minutes": "5"}))

    def test_search_logs_groups_repeated_errors_and_metrics_see_them(self):
        failures.inject(self.settings, "bad_deploy")
        generate_direct(self.settings, 6)
        logs = execute_tool(self.ctx, "search_logs", {"query": "KeyError"})
        self.assertIn("x6", logs)
        self.assertIn("apply_coupon", logs)
        self.assertIn("error_rate=1.0", execute_tool(self.ctx, "query_metrics", {}))
        self.assertIn("a1b2c3d", execute_tool(self.ctx, "get_recent_deploys", {}))

    def test_filtered_search_shows_what_the_filter_hid(self):
        failures.inject(self.settings, "bad_deploy")
        generate_direct(self.settings, 3)
        out = execute_tool(self.ctx, "search_logs", {"level": "WARNING"})
        self.assertIn("No matching", out)
        self.assertIn("ERROR=3", out)  # the model learns errors exist at another level
        self.assertIn("ERROR=3", execute_tool(self.ctx, "search_logs", {"query": "KeyError"}))

    def test_tool_output_is_redacted(self):
        with open(self.settings.log_file, "a") as f:
            f.write(json.dumps({"ts": "2999-01-01T00:00:00+00:00", "level": "ERROR", "msg": "login",
                                "error": "password=hunter2 for bob@example.com"}) + "\n")
        out = execute_tool(self.ctx, "search_logs", {"query": "login", "minutes": 1440 * 365 * 100})
        self.assertNotIn("hunter2", out)
        self.assertNotIn("bob@example.com", out)


class TestAgentAndLLM(Base):
    def setUp(self):
        super().setUp()
        failures.record_deploy(self.settings, "a1b2c3d", "Add coupon integration", "dev-alice")
        self.store.ingest_alert(ALERT)
        self.incident = self.store.claim_next()
        self.ctx = ToolContext(self.settings, self.store)

    def test_rollback_without_a_recent_deploy_is_rejected_then_repaired(self):
        self.settings.deploys_file.unlink()
        failures.set_mode(self.settings, "db_pool_exhausted")
        generate_direct(self.settings, 6)  # failing requests, so a restart is a valid suggestion
        llm = self.llm([text_reply(final_json("rollback_deploy")), text_reply(final_json("restart_service"))])
        diag = investigate(self.incident, self.ctx, llm)
        self.assertEqual(diag["recommended_action"]["name"], "restart_service")
        self.assertIn("answer_rejected", [e["kind"] for e in self.store.events(self.incident["id"])])

    def test_persistent_unjustified_rollback_escalates_to_a_human(self):
        self.settings.deploys_file.unlink()
        diag = investigate(self.incident, self.ctx, self.llm([text_reply(final_json("rollback_deploy"))] * 3))
        self.assertEqual(diag["recommended_action"]["name"], "none")
        self.assertIn("no deploy or config change", diag["recommended_action"]["reason"])

    def test_our_own_earlier_action_does_not_justify_a_rollback(self):
        failures.record_deploy(self.settings, "restart", "Service restart by oncall-ai", "oncall-ai")
        self.settings.deploys_file.write_text(json.dumps(
            [d for d in json.loads(self.settings.deploys_file.read_text()) if d["author"] == "oncall-ai"]))
        diag = investigate(self.incident, self.ctx, self.llm([text_reply(final_json("rollback_deploy"))] * 3))
        self.assertEqual(diag["recommended_action"]["name"], "none")

    def test_restart_is_blocked_when_no_requests_are_failing(self):
        generate_direct(self.settings, 6)  # healthy traffic: nothing is failing
        diag = investigate(self.incident, self.ctx, self.llm([text_reply(final_json("restart_service"))] * 3))
        self.assertEqual(diag["recommended_action"]["name"], "none")
        self.assertIn("no failing requests", diag["recommended_action"]["reason"])

    def test_restart_is_allowed_when_requests_are_failing(self):
        failures.set_mode(self.settings, "db_pool_exhausted")
        generate_direct(self.settings, 6)
        diag = investigate(self.incident, self.ctx, self.llm([text_reply(final_json("restart_service"))]))
        self.assertEqual(diag["recommended_action"]["name"], "restart_service")

    def test_parse_diagnosis_validation(self):
        self.assertEqual(parse_diagnosis("```json\n" + final_json() + "\n```")["confidence"], 0.9)
        for bad in ("no json", '{"root_cause": ""}', json.dumps({"root_cause": "x", "confidence": 2, "evidence": ["e"]}),
                    json.dumps({"root_cause": "x", "confidence": 0.5, "evidence": []}),
                    final_json(action="drop_database")):
            with self.assertRaises(ValueError):
                parse_diagnosis(bad)

    def test_agent_uses_tools_then_answers(self):
        llm = self.llm([tool_reply("search_logs", {"query": "KeyError"}), text_reply(final_json())])
        diag = investigate(self.incident, self.ctx, llm)
        self.assertEqual(diag["recommended_action"]["name"], "rollback_deploy")
        self.assertEqual(diag["tool_calls"], 1)
        self.assertIn("tool_call", [e["kind"] for e in self.store.events(self.incident["id"])])

    def test_agent_repairs_invalid_answer(self):
        llm = self.llm([text_reply("I think it is the deploy"), text_reply(final_json())])
        self.assertEqual(investigate(self.incident, self.ctx, llm)["confidence"], 0.9)
        self.assertIn("answer_rejected", [e["kind"] for e in self.store.events(self.incident["id"])])

    def test_agent_gives_up_after_repeated_garbage(self):
        llm = self.llm([text_reply("nope")] * 5)
        with self.assertRaises(ValueError):
            investigate(self.incident, self.ctx, llm)

    def test_low_confidence_never_proposes_an_action(self):
        diag = investigate(self.incident, self.ctx, self.llm([text_reply(final_json(confidence=0.3))]))
        self.assertEqual(diag["recommended_action"]["name"], "none")
        self.assertIn("below", diag["recommended_action"]["reason"])

    def test_step_budget_forces_a_final_answer_without_tools(self):
        loops = [tool_reply("get_recent_deploys", {}, f"c{i}") for i in range(3)]
        backend = Scripted(loops + [text_reply(final_json())])
        llm = LLMClient("m", backend=backend, sleep=lambda s: None)
        diag = investigate(self.incident, self.ctx, llm, max_steps=3)
        self.assertEqual(diag["tool_calls"], 3)
        self.assertIsNone(backend.calls[-1]["tools"])

    def test_llm_falls_back_to_second_model(self):
        def backend(messages, tools, model, timeout):
            if model == "primary":
                raise TimeoutError("rate limited")
            return text_reply("hello")

        llm = LLMClient("primary", "fallback", backend=backend, attempts=2, sleep=lambda s: None)
        self.assertEqual(llm.chat([{"role": "user", "content": "hi"}]).content, "hello")
        self.assertEqual(llm.fallbacks_used, 1)

    def test_llm_raises_when_all_models_fail(self):
        def backend(*a):
            raise TimeoutError("down")

        with self.assertRaises(RuntimeError):
            LLMClient("a", "b", backend=backend, attempts=2, sleep=lambda s: None).chat([])


class TestEndToEnd(Base):
    def _incident_with_diagnosis(self, action):
        failures.inject(self.settings, "bad_deploy")
        generate_direct(self.settings, 20)
        self.store.ingest_alert(ALERT)
        llm = self.llm([tool_reply("search_logs", {"query": "KeyError"}),
                        tool_reply("get_recent_deploys", {}, "c2"),
                        text_reply(final_json(action=action))])
        self.assertEqual(run_once(self.store, self.settings, llm), 1)

    def test_fault_to_verified_fix(self):
        self._incident_with_diagnosis("rollback_deploy")
        inc = self.store.get_incident(1)
        self.assertEqual(inc["status"], AWAITING)
        self.assertEqual(inc["proposed_action"]["name"], "rollback_deploy")

        self.assertTrue(actions.approve(self.store, 1))
        self.assertFalse(actions.approve(self.store, 1))  # double-click must not run the action twice

        ok = actions.execute_and_verify(self.store, self.settings,
                                        1, sleep=lambda s: generate_direct(self.settings, 10))
        self.assertTrue(ok)
        self.assertEqual(self.store.get_incident(1)["status"], RESOLVED)
        self.assertEqual(failures.get_mode(self.settings), "none")
        kinds = [e["kind"] for e in self.store.events(1)]
        for expected in ("alert_received", "investigation_started", "tool_call", "diagnosis",
                         "approved", "action_executed", "verified"):
            self.assertIn(expected, kinds)

    def test_wrong_fix_is_caught_by_verification(self):
        self._incident_with_diagnosis("restart_service")  # restart does not fix a bad deploy
        actions.approve(self.store, 1)
        ok = actions.execute_and_verify(self.store, self.settings,
                                        1, sleep=lambda s: generate_direct(self.settings, 10))
        self.assertFalse(ok)
        self.assertEqual(self.store.get_incident(1)["status"], FAILED)
        self.assertIn("verification_failed", [e["kind"] for e in self.store.events(1)])

    def test_verification_ignores_pre_fix_errors(self):
        failures.inject(self.settings, "bad_deploy")
        generate_direct(self.settings, 20)  # old errors must not count against the fix
        import time
        failures.set_mode(self.settings, "none")
        since = time.time()
        stats_before = window_stats(self.settings.log_file, since)
        self.assertEqual(stats_before["requests"], 0)

    def test_no_traffic_means_no_false_success(self):
        failures.inject(self.settings, "bad_deploy")
        t = [0.0]
        ok, _, reason = actions.verify_recovery(self.settings, 0.0 + 10**10, sleep=lambda s: t.__setitem__(0, t[0] + s),
                                                clock=lambda: t[0])
        self.assertFalse(ok)
        self.assertIn("not enough", reason)

    def test_rejected_action_never_executes(self):
        self._incident_with_diagnosis("rollback_deploy")
        self.assertTrue(actions.reject(self.store, 1))
        self.assertFalse(actions.execute_and_verify(self.store, self.settings, 1))
        self.assertEqual(failures.get_mode(self.settings), "bad_deploy")

    def test_investigation_crash_is_retried_then_escalated(self):
        self.store.ingest_alert(ALERT)
        llm = self.llm([RuntimeError("provider down")] * 20, attempts=1)
        self.assertEqual(run_once(self.store, self.settings, llm), 1)
        self.assertEqual(self.store.get_incident(1)["status"], OPEN)  # scheduled for retry with backoff


if __name__ == "__main__":
    unittest.main()
