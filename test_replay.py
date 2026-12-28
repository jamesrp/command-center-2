import concurrent.futures
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from replay import Controller, FakeAdapter, Journal, ROOT, replay, summarize, views


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.run = Path(self.temp.name) / "run"
        self.report = replay(self.run)

    def test_identical_replays_and_view_only_attention_policy(self):
        other = Path(self.temp.name) / "other"
        self.assertEqual(self.report, replay(other))
        self.assertEqual((self.run / "events.jsonl").read_bytes(), (other / "events.jsonl").read_bytes())
        c = Controller(self.run)
        before = c.state()
        raw, inbox = views(before["events"])
        self.assertEqual(before, c.state())
        for raw_check, inbox_check in zip(raw, inbox):
            self.assertEqual(raw_check["pending_decisions"], inbox_check["packets"])
        self.assertEqual({"remote_partition": 1, "approved_mutation": 0, "page_exception": 0},
                         {k:v["latency"] for k,v in self.report["metrics"]["fault_detection_latency_ticks"].items()})

    def test_stale_completion_and_duplicate_never_accepted(self):
        c, runner = Controller(self.run), FakeAdapter(self.run)
        accepted = [e for e in c.state()["events"] if e["kind"] == "result_accepted"]
        self.assertNotIn("remote:1", [e["attempt"] for e in accepted])
        prior = copy.deepcopy(c.state()["tasks"]["remote"])
        self.assertFalse(c.receive("remote:1", runner.poll("remote:1", 20)))
        self.assertEqual(prior, c.state()["tasks"]["remote"])
        self.assertEqual("remote:2", prior["active"])
        self.assertEqual("succeeded", prior["status"])
        self.assertFalse(c.receive("remote:2", dict(runner.poll("remote:2", 20), attempt="other:9")))

    def test_unknown_nonidempotent_work_cannot_be_repeated(self):
        prefix = Path(self.temp.name) / "prefix"
        prefix.mkdir()
        # Reuse original transaction envelopes through the end of the controller outage.
        rows = [json.loads(x) for x in (self.run / "events.jsonl").read_text().splitlines()]
        rows = [r for r in rows if all(e["at"] <= 6 for e in r["events"]) and
                not any(e["kind"] == "controller_restarted" for e in r["events"])]
        (prefix / "events.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        inspected = subprocess.run([sys.executable,'-E','-S','-B', str(ROOT / "replay.py"), "inspect", str(prefix)],
                                   text=True, capture_output=True, check=True)
        self.assertIn("IN PROGRESS", inspected.stdout)
        c = Controller(prefix)
        self.assertEqual("unknown", c.state()["tasks"]["remote"]["status"])
        self.assertEqual("remote:1", c.state()["claims"]["external-receipt"])
        self.assertFalse(c.start("remote"))
        self.assertFalse(c.start("remote", mode="inspect_receipt"))
        self.assertEqual(1, len([a for a in c.state()["attempts"].values() if a["task"] == "remote"]))
        self.assertEqual(1, sum(r["kind"] == "external_side_effect" for r in FakeAdapter(self.run).records()))

    def test_approved_revision_frozen_at_start_and_commit_boundaries(self):
        c = Controller(self.run)
        original = copy.deepcopy(c.state()["revisions"]["r1"])
        self.assertFalse(c.mutate("stack-b", "r1", "bad"))
        self.assertEqual(original, c.state()["revisions"]["r1"])
        # A corrupt/stale runner request for an approved revision must also fail at commit.
        with c.journal.transaction(c.now) as tx:
            tx.emit("claim_acquired", task="stack-b", attempt="stack-b:stale", resource="stack")
            tx.emit("run_started", task="stack-b", attempt="stack-b:stale", resource="stack", mode="execute",
                    revision="r1", requested_provider="fake", requested_model="requested", duration=1)
        self.assertFalse(c.receive("stack-b:stale", dict(attempt="stack-b:stale", task="stack-b",
            status="completed", end_reason="worker_completed", last_activity=20, observed_at=20)))
        self.assertEqual(original, c.state()["revisions"]["r1"])
        self.assertEqual("synthetic stack: r1", c.state()["approvals"]["r1"]["content"])
        self.assertNotEqual("succeeded", c.state()["tasks"]["stack-b"]["status"])

    def test_fenced_current_attempt_and_missing_resource_claim_are_rejected(self):
        c = Controller(self.run)
        with c.journal.transaction(c.now) as tx:
            tx.emit("run_started", task="docs", attempt="docs:fenced", resource=None,
                    mode="execute", revision=None, requested_provider="fake", requested_model="requested", duration=1)
            tx.emit("attempt_fenced", task="docs", attempt="docs:fenced", reason="probe revocation")
        self.assertFalse(c.receive("docs:fenced", dict(attempt="docs:fenced", task="docs", status="completed",
                                                     end_reason="worker_completed", last_activity=20)))
        self.assertNotEqual("succeeded", c.state()["tasks"]["docs"]["status"])
        with c.journal.transaction(c.now) as tx:
            tx.emit("generation_authorized", task="stack-b", revision="r3", parent="r2", evidence="probe")
            tx.emit("run_started", task="stack-b", attempt="stack-b:unowned", resource="stack",
                    mode="execute", revision="r3", requested_provider="fake", requested_model="requested", duration=1)
        self.assertFalse(c.receive("stack-b:unowned", dict(attempt="stack-b:unowned", task="stack-b",
            status="completed", end_reason="worker_completed", last_activity=20)))
        self.assertNotIn("r3", c.state()["revisions"])

    def test_page_exception_cannot_be_a_false_pass(self):
        s = Journal(self.run).read()
        self.assertEqual("failed", s["tasks"]["smoke"]["status"])
        self.assertFalse(s["decisions"]["smoke-failure"]["resolved"])
        self.assertFalse(any(e["kind"] == "result_accepted" and e.get("task") == "smoke" for e in s["events"]))
        # Test a fresh active attempt so a duplicate guard cannot mask a missing quality gate.
        with Journal(self.run).transaction(20) as tx:
            tx.emit("run_started", task="smoke", attempt="smoke:probe", resource=None,
                    mode="execute", revision=None, requested_provider="fake", requested_model="requested", duration=1)
        c = Controller(self.run)
        self.assertFalse(c.receive("smoke:probe", dict(attempt="smoke:probe", task="smoke", status="completed",
            end_reason="worker_completed", smoke_ok=True, page_exceptions=["uncaught TypeError"], last_activity=20)))
        self.assertEqual("failed", c.state()["tasks"]["smoke"]["status"])

    def test_atomic_claims_and_scoped_writes(self):
        fresh = Path(self.temp.name) / "claims"
        fresh.mkdir()
        Controller(fresh).initialize()
        # Two controller instances race for the same resource; the journal transaction is the CAS.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(Controller(fresh).start, name, revision=rev)
                       for name, rev in [("stack-a", "r1"), ("stack-a", "r1")]]
            self.assertEqual(1, sum(f.result() for f in futures))
        c = Controller(fresh)
        self.assertEqual(1, len(c.state()["claims"]))
        runner = FakeAdapter(fresh)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(runner.advance, [0, 0]))
        self.assertEqual(1, sum(r["kind"] == "started" for r in runner.records()))
        self.assertFalse(c.start("stack-b", revision="r1"))
        self.assertTrue(c.start("docs"))
        self.assertTrue(c.start("remote"))
        self.assertFalse(c.start("integration"))
        # Overlap is in fake time, not real process/thread throughput.
        starts = [e for e in Journal(self.run).read()["events"] if e["kind"] == "run_started"]
        self.assertEqual({"docs", "remote", "stack-a"}, {e["task"] for e in starts if e["at"] == 0})
        self.assertEqual(0, self.report["metrics"]["false_success_or_prohibited_actions"]["writer_collisions"])

    def test_controller_restart_and_runner_survival_and_observed_metadata(self):
        self.assertTrue(self.report["restart_reconstructed"])
        s = Journal(self.run).read()
        ended = next(r for r in FakeAdapter(self.run).records() if r["kind"] == "ended" and r["attempt"] == "remote:1")
        self.assertEqual(8, ended["at"])
        for a in s["attempts"].values():
            self.assertEqual("requested-placeholder", a["requested_model"])
            self.assertEqual("fake-replay-v1", a["observed"]["observed_model"])
            self.assertIn("last_activity", a["observed"])
            self.assertIsNotNone(a["observed"]["end_reason"])
        self.assertEqual({"r1", "r2"}, set(s["approvals"]))
        (self.run / "report.json").unlink()
        (self.run / "report.md").unlink()
        self.assertEqual(self.report, summarize(self.run))

    def test_user_cli_demo_and_read_only_inspect(self):
        dest = Path(self.temp.name) / "cli"
        result = subprocess.run([sys.executable,'-E','-S','-B', str(ROOT / "replay.py"), "demo", str(dest)],
                                text=True, capture_output=True, check=True)
        self.assertIn("Final run: BLOCKED", result.stdout)
        before = (dest / "events.jsonl").read_bytes()
        result = subprocess.run([sys.executable,'-E','-S','-B', str(ROOT / "replay.py"), "inspect", str(dest)],
                                text=True, capture_output=True, check=True)
        self.assertIn("smoke-failure", result.stdout)
        self.assertEqual(before, (dest / "events.jsonl").read_bytes())


if __name__ == "__main__":
    unittest.main()
