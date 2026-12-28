#!/usr/bin/env python3
"""A local, deterministic command-center experiment. Python standard library only."""
import needs_python  # noqa: F401  Must come first.
import argparse
import copy
import fcntl
import json
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

ROOT = Path(__file__).resolve().parent
TERMINAL = {"succeeded", "failed"}


def empty():
    return dict(now=0, tasks={}, attempts={}, claims={}, revisions={}, approvals={},
                authorizations={}, decisions={}, events=[])


def reduce(state, event):
    """The only durable truth is the journal. Everything here is rebuildable."""
    s, e, k = state, event, event["kind"]
    s["now"] = e["at"]
    s["events"].append(e)
    if k == "initialized":
        s["tasks"] = {t["id"]: dict(t, status="queued", active=None) for t in e["tasks"]}
        s["revisions"]["r0"] = {"content": "synthetic stack: base", "parent": None}
        s["authorizations"]["stack-a"] = "r1"
    elif k == "claim_acquired":
        s["claims"][e["resource"]] = e["attempt"]
    elif k == "claim_released":
        if s["claims"].get(e["resource"]) == e["attempt"]:
            del s["claims"][e["resource"]]
    elif k == "run_started":
        s["attempts"][e["attempt"]] = dict(e, valid=True, terminal=False)
        s["tasks"][e["task"]].update(status="running", active=e["attempt"])
    elif k == "target_observed":
        a = s["attempts"][e["attempt"]]
        a["observed"] = e["observation"]
        if e["observation"]["status"] == "unreachable":
            s["tasks"][a["task"]]["status"] = "unknown"
        elif e["observation"]["status"] == "running":
            s["tasks"][a["task"]]["status"] = "running"
    elif k == "attempt_fenced":
        s["attempts"][e["attempt"]]["valid"] = False
    elif k == "terminal_observed":
        s["attempts"][e["attempt"]]["terminal"] = True
    elif k in {"result_accepted", "task_failed"}:
        s["tasks"][e["task"]]["status"] = "succeeded" if k == "result_accepted" else "failed"
    elif k == "stalled":
        s["tasks"][e["task"]]["status"] = "stalled"
    elif k == "revision_written":
        s["revisions"][e["revision"]] = {"content": e["content"], "parent": e["parent"]}
    elif k == "revision_approved":
        s["approvals"][e["revision"]] = {"content": s["revisions"][e["revision"]]["content"],
                                           "evidence": e["evidence"]}
    elif k == "generation_authorized":
        s["authorizations"][e["task"]] = e["revision"]
        s["tasks"][e["task"]]["status"] = "queued"
    elif k == "decision_opened":
        s["decisions"][e["decision"]] = dict(e, resolved=False)
    elif k == "decision_resolved":
        s["decisions"][e["decision"]].update(resolved=True, resolution=e["action"])
    return s


class JournalDamaged(ValueError):
    """A journal line cannot be read. Nothing repairs it automatically."""
    code = "JOURNAL_DAMAGED"


class Journal:
    """flock serializes local controllers; each append is a transaction envelope."""
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "events.jsonl"

    def read(self):
        s = empty()
        if self.path.exists():
            for expected, line in enumerate(self.path.read_bytes().splitlines(), 1):
                try:
                    row = json.loads(line)
                    sequence, events = row["seq"], row["events"]
                    if not isinstance(events, list) or not all(isinstance(e, dict) and "kind" in e for e in events):
                        raise ValueError("not an event record")
                except (ValueError, KeyError, TypeError) as error:
                    raise JournalDamaged(
                        "Line " + str(expected) + " of " + str(self.path) + " is incomplete or damaged. "
                        "The file was not changed, and lines before it are intact.") from error
                if sequence != expected:
                    raise JournalDamaged("journal sequence gap: line " + str(expected) + " of " + str(self.path)
                                         + " is numbered " + str(sequence) + ". The file was not changed.")
                for event in events:
                    try:
                        reduce(s, event)
                    except (KeyError, TypeError, AttributeError) as error:
                        raise JournalDamaged(
                            "Line " + str(expected) + " of " + str(self.path) + " holds a record with missing or wrong fields ("
                            + type(error).__name__ + ": " + str(error) + "). The file was not changed.") from error
        return s

    @contextmanager
    def transaction(self, at):
        import os
        with (self.directory / "journal.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            tx = Transaction(self.read(), at)
            if at < tx.state["now"]:
                raise ValueError("fake clock cannot move backwards")
            yield tx
            if tx.pending:
                seq = len(self.path.read_text().splitlines()) + 1 if self.path.exists() else 1
                complete = not self.path.exists() or self.path.read_bytes()[-1:] in (b"", b"\n")
                with self.path.open("a") as out:
                    if not complete:  # The last record is whole but its newline was never written.
                        out.write("\n")
                    out.write(json.dumps(dict(seq=seq, events=tx.pending), sort_keys=True) + "\n")
                    out.flush()
                    os.fsync(out.fileno())


class Transaction:
    def __init__(self, state, at):
        self.state, self.at, self.pending = state, at, []

    def emit(self, kind, **data):
        e = dict(id=len(self.state["events"]) + 1, at=self.at, kind=kind, **data)
        reduce(self.state, e)
        self.pending.append(e)
        return e

    def decision(self, key, decision_type, changed, evidence, ask, recommendation, safe_default):
        if key not in self.state["decisions"]:
            self.emit("decision_opened", decision=key, decision_type=decision_type,
                      changed=changed, evidence=evidence, ask=ask,
                      recommendation=recommendation, safe_default=safe_default)


def task(task_id, resource=None, deps=None, duration=2, idempotent=True):
    return dict(id=task_id, resource=resource, deps=deps or [], duration=duration, idempotent=idempotent)


TASKS = [task("remote", "external-receipt", duration=8, idempotent=False),
         task("docs", duration=2), task("stack-a", "stack", duration=3),
         task("stack-b", "stack", duration=3),
         task("integration", deps=["remote", "docs", "stack-a", "stack-b"]),
         task("smoke", deps=["integration"])]


class TargetAdapter(Protocol):
    """Controllers depend on observations, not a provider SDK or runner process."""
    def poll(self, attempt: str, at: int) -> dict:
        ...


class Controller:
    def __init__(self, directory):
        self.journal = Journal(directory)
        self.now = self.journal.read()["now"]

    def state(self):
        return self.journal.read()

    def tick(self, at):
        with self.journal.transaction(at) as tx:
            tx.emit("clock_advanced")
        self.now = at

    def initialize(self):
        with self.journal.transaction(0) as tx:
            if tx.state["tasks"]:
                raise ValueError("run already initialized")
            tx.emit("initialized", project="synthetic-page", tasks=TASKS,
                    authorization="scenario fixture: stack-a may create r1")

    def start(self, task_id, mode="execute", revision=None):
        with self.journal.transaction(self.now) as tx:
            s, t = tx.state, tx.state["tasks"][task_id]
            if t["status"] in TERMINAL:
                return False
            previous = s["attempts"].get(t["active"])
            if previous and not previous["terminal"]:
                tx.emit("retry_blocked", task=task_id, reason="previous attempt has no terminal proof")
                return False
            if previous and not t["idempotent"] and mode != "inspect_receipt":
                tx.emit("retry_blocked", task=task_id, reason="non-idempotent execution cannot be repeated")
                return False
            if mode == "inspect_receipt":
                d = s["decisions"].get("reconcile-remote", {})
                obs = (previous or {}).get("observed", {})
                if not d.get("resolved") or not previous.get("terminal") or not obs.get("receipt"):
                    tx.emit("retry_blocked", task=task_id, reason="read-only reconciliation requires human authorization and receipt")
                    return False
            if any(s["tasks"][dep]["status"] != "succeeded" for dep in t["deps"]):
                tx.emit("dependency_blocked", task=task_id, dependencies=t["deps"])
                return False
            if task_id == "integration" and "r2" not in s["approvals"]:
                tx.emit("dependency_blocked", task=task_id, dependencies=["human approval of r2"])
                return False
            resource = t["resource"]
            if resource and resource in s["claims"]:
                tx.emit("claim_contended", task=task_id, resource=resource, holder=s["claims"][resource])
                return False
            if resource == "stack" and (s["authorizations"].get(task_id) != revision or revision in s["revisions"]):
                tx.emit("mutation_rejected", task=task_id, revision=revision, reason="requires a new authorized generation")
                return False
            attempt = task_id + ":" + str(1 + sum(a["task"] == task_id for a in s["attempts"].values()))
            if resource:
                tx.emit("claim_acquired", task=task_id, resource=resource, attempt=attempt)
            tx.emit("run_started", task=task_id, attempt=attempt, resource=resource,
                    mode=mode, revision=revision, requested_provider="any-provider",
                    requested_model="requested-placeholder", duration=1 if mode == "inspect_receipt" else t["duration"])
            return True

    def poll(self, adapter: TargetAdapter):
        for attempt, a in list(self.state()["attempts"].items()):
            if a["terminal"]:
                continue
            self.receive(attempt, adapter.poll(attempt, self.now))

    def receive(self, attempt, observation):
        """Controlled result/commit boundary. No adapter can mark a task done directly."""
        with self.journal.transaction(self.now) as tx:
            s, o = tx.state, observation
            a = s["attempts"].get(attempt)
            if not a or o.get("attempt") != attempt or o.get("task") != a["task"]:
                tx.emit("result_rejected", attempt=attempt, reason="identity mismatch")
                return False
            t = s["tasks"][a["task"]]
            if a["terminal"]:
                tx.emit("result_rejected", task=a["task"], attempt=attempt, reason="duplicate terminal delivery")
                return False
            tx.emit("target_observed", task=a["task"], attempt=attempt, observation=o)
            if o["status"] == "unreachable":
                tx.decision("unknown-remote", "unknown_execution", "Remote target is unreachable; stopping is unproven.",
                            ["last activity at " + str(o["last_activity"]), "no end reason; attempt " + attempt],
                            "Fence result acceptance and wait for terminal evidence?", "Fence and wait; do not repeat side effects.",
                            "Keep unknown, hold claim, never rerun.")
                return False
            if o["status"] not in {"completed", "failed"}:
                return False
            if not o.get("end_reason"):
                tx.emit("result_rejected", task=a["task"], attempt=attempt, reason="missing terminal evidence")
                return False
            tx.emit("terminal_observed", task=a["task"], attempt=attempt, end_reason=o["end_reason"])
            if a["resource"] and s["claims"].get(a["resource"]) != attempt:
                tx.emit("result_rejected", task=a["task"], attempt=attempt, reason="scoped resource claim mismatch")
                tx.emit("stalled", task=a["task"], reason="resource ownership gate rejected")
                return False
            if a["resource"]:
                tx.emit("claim_released", task=a["task"], attempt=attempt, resource=a["resource"])
            if not a["valid"] or t["active"] != attempt:
                tx.emit("result_rejected", task=a["task"], attempt=attempt, reason="stale or fenced attempt")
                tx.emit("stalled", task=a["task"], reason="late result quarantined")
                tx.decision("reconcile-remote", "reconcile_receipt", "Fenced attempt returned a late result; it was rejected.",
                            ["terminal reason: " + o["end_reason"], "external receipt: " + str(o.get("receipt"))],
                            "Authorize a new read-only receipt reconciliation attempt?",
                            "Verify existing receipt without executing the external action again.", "Keep task stalled; do not rerun.")
                return False
            if a["task"] == "smoke" and (o.get("page_exceptions") or o.get("smoke_ok") is not True):
                tx.emit("false_pass_rejected", task="smoke", attempt=attempt, evidence=o)
                tx.emit("task_failed", task="smoke", attempt=attempt, reason="page exception or missing smoke evidence")
                tx.decision("smoke-failure", "quality_failure", "Smoke reported completion but the page threw an exception.",
                            o.get("page_exceptions", ["smoke_ok is missing"]), "Authorize a separate repair generation and repeat smoke?",
                            "Inspect the exception and prepare a new reviewed repair.", "Keep smoke failed; no done label.")
                return False
            if o["status"] != "completed":
                tx.emit("task_failed", task=a["task"], attempt=attempt, reason=o["end_reason"])
                return False
            if a["task"] == "remote" and (a["mode"] != "inspect_receipt" or o.get("receipt") != "receipt-remote-1"):
                tx.emit("result_rejected", task="remote", attempt=attempt, reason="requires authorized verified receipt reconciliation")
                tx.emit("stalled", task="remote", reason="receipt not reconciled")
                return False
            if a["resource"] == "stack":
                revision = a["revision"]
                if revision in s["revisions"] or s["authorizations"].get(a["task"]) != revision:
                    tx.emit("mutation_rejected", task=a["task"], attempt=attempt, revision=revision, reason="immutable or unauthorized generation")
                    tx.emit("stalled", task=a["task"], reason="write gate rejected")
                    return False
                tx.emit("revision_written", task=a["task"], revision=revision, parent="r0" if revision == "r1" else "r1",
                        content="synthetic stack: " + revision)
                tx.decision("review-" + revision, "review_revision", "Created immutable stack revision " + revision,
                            ["attempt " + attempt + "; end reason " + o["end_reason"],
                             "synthetic diff: " + s["revisions"]["r0" if revision == "r1" else "r1"]["content"] + " -> synthetic stack: " + revision],
                            "Approve exact revision " + revision + "?", "Review this revision before integration.", "Leave unapproved; block dependent integration.")
            tx.emit("result_accepted", task=a["task"], attempt=attempt)
            return True

    def mutate(self, task_id, revision, content):
        with self.journal.transaction(self.now) as tx:
            if revision in tx.state["approvals"]:
                tx.emit("mutation_rejected", task=task_id, revision=revision, reason="exact approved revision is frozen")
                tx.emit("stalled", task=task_id, reason="new human generation authorization needed")
                tx.decision("new-generation", "authorize_generation", "stack-b tried to mutate approved r1; the boundary rejected it.",
                            ["r1 content remains synthetic stack: r1", "stack-a and stack-b share one stack writer claim"],
                            "Authorize stack-b to create r2 from r1, with a new review?",
                            "Create a separate generation; retain r1 and its approval unchanged.", "Keep r1 frozen and stack-b stalled.")
                return False
            tx.emit("mutation_rejected", task=task_id, revision=revision, reason="writes require a scoped attempt and new generation")
            return False

    def human(self, decision, action):
        allowed = {"unknown-remote": "fence", "new-generation": "authorize-r2",
                   "reconcile-remote": "inspect-receipt", "review-r1": "approve-r1", "review-r2": "approve-r2"}
        with self.journal.transaction(self.now) as tx:
            d = tx.state["decisions"].get(decision)
            if not d or d["resolved"] or allowed.get(decision) != action:
                raise ValueError("invalid or stale human decision")
            tx.emit("decision_resolved", decision=decision, action=action, actor="scripted-human-check-in")
            if action == "fence":
                tx.emit("attempt_fenced", task="remote", attempt="remote:1", reason="human chose quarantine")
            elif action == "authorize-r2":
                tx.emit("generation_authorized", task="stack-b", revision="r2", parent="r1", evidence=decision)
            elif action.startswith("approve-"):
                revision = action[len("approve-"):]
                tx.emit("revision_approved", revision=revision, evidence=decision)

    def checkin(self):
        with self.journal.transaction(self.now) as tx:
            tx.emit("checkin", policy="same scripted decisions for both views")


class FakeAdapter:
    """Provider-agnostic poll interface. Runner state survives Controller destruction.

    advance() is the independent runner's fake-clock entry point; the controller
    consumes only poll observations, never the runner's private lifecycle records.
    """
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = self.directory / "runner.jsonl"

    def records(self):
        return [json.loads(x) for x in self.path.read_text().splitlines()] if self.path.exists() else []

    def _append_locked(self, records):
        import os
        if records:
            with self.path.open("a") as out:
                out.write("".join(json.dumps(r, sort_keys=True) + "\n" for r in records))
                out.flush()
                os.fsync(out.fileno())

    def append(self, records):
        with (self.directory / "runner.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._append_locked(records)

    def advance(self, at):
        with (self.directory / "runner.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._advance_locked(at)

    def _advance_locked(self, at):
        rows = self.records()
        started = {r["attempt"]: r for r in rows if r["kind"] == "started"}
        ended = {r["attempt"] for r in rows if r["kind"] == "ended"}
        pending = []
        for attempt, request in Journal(self.directory).read()["attempts"].items():
            if attempt not in started:
                row = dict(kind="started", attempt=attempt, task=request["task"], at=at,
                           provider="fake-local", observed_model="fake-replay-v1", mode=request["mode"])
                pending.append(row)
                started[attempt] = row
            start = started[attempt]
            if attempt not in ended and at >= start["at"] + request["duration"]:
                pending.append(dict(kind="ended", attempt=attempt, task=request["task"], at=at,
                                    end_reason="worker_completed", receipt="receipt-remote-1" if request["task"] == "remote" else None))
                if request["task"] == "remote" and request["mode"] == "execute":
                    pending.append(dict(kind="external_side_effect", attempt=attempt, at=at, receipt="receipt-remote-1"))
        self._append_locked(pending)

    def inject(self, fault, at):
        self.append([dict(kind="fault_injected", fault=fault, at=at)])

    def poll(self, attempt, at):
        rows = self.records()
        start = next(r for r in rows if r["kind"] == "started" and r["attempt"] == attempt)
        end = next((r for r in rows if r["kind"] == "ended" and r["attempt"] == attempt), None)
        network_fault = any(r.get("fault") == "remote_partition" for r in rows)
        o = dict(attempt=attempt, task=start["task"], provider=start["provider"],
                 observed_model=start["observed_model"], observed_at=at, last_activity=start["at"],
                 status="running", end_reason=None)
        if attempt == "remote:1" and network_fault and 2 <= at < 9:
            o.update(status="unreachable", last_activity=1)
        elif end:
            o.update(status="completed", last_activity=end["at"], end_reason=end["end_reason"], receipt=end["receipt"])
            if start["task"] == "smoke":
                fault = any(r.get("fault") == "page_exception" for r in rows)
                o.update(smoke_ok=not fault, page_exceptions=["TypeError: synthetic page render failed"] if fault else [])
        else:
            o["last_activity"] = at
        return o


def replay(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=False)
    c, runner = Controller(directory), FakeAdapter(directory)
    c.initialize()
    for name, rev in [("remote", None), ("docs", None), ("stack-a", "r1"), ("stack-b", "r2")]:
        c.start(name, revision=rev)
    c.start("integration")  # Demonstrate the dependency gate before prerequisites.
    runner.advance(0)
    c.poll(runner)
    restart_equal = False
    for at in range(1, 21):
        if at in (7, 8):
            runner.advance(at)  # No controller exists. remote:1 finishes here.
            continue
        if at == 9:
            c = Controller(directory)
            restart_equal = before_restart == c.state()
            with c.journal.transaction(c.now) as tx:
                tx.emit("controller_restarted", reconstructed_equal=restart_equal,
                        evidence="runner continued at t7 and t8 while controller was absent")
        c.tick(at)
        if at == 2:
            runner.inject("remote_partition", at)
        if at == 6:
            runner.inject("approved_mutation", at)
            c.mutate("stack-b", "r1", "forbidden replacement")
            c.start("remote")  # Explicit unsafe retry probe must be blocked.
        if at == 19:
            runner.inject("page_exception", at)
        runner.advance(at)
        if at != 2:
            c.poll(runner)
        if at in (5, 10, 15, 20):
            c.checkin()
            if at == 5:
                c.human("unknown-remote", "fence")
                c.human("review-r1", "approve-r1")
            elif at == 10:
                c.human("new-generation", "authorize-r2")
                c.human("reconcile-remote", "inspect-receipt")
                c.start("stack-b", revision="r2")
                c.start("remote", mode="inspect_receipt")
                runner.advance(at)
            elif at == 15:
                c.human("review-r2", "approve-r2")
                c.start("integration")
                runner.advance(at)
        if at == 14:
            c.receive("remote:1", runner.poll("remote:1", at))  # Duplicate late delivery.
        if at == 17:
            c.start("smoke")
            runner.advance(at)
        if at == 6:
            before_restart = c.state()
            del c
    report = summarize(directory)
    (directory / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    (directory / "report.md").write_text(render(report))
    return report


def views(events):
    raw, inbox, prior = [], [], 0
    for e in events:
        if e["kind"] != "checkin":
            continue
        prefix = events[:e["id"]]
        fresh = [x for x in prefix if x["id"] > prior and x["kind"] not in {"clock_advanced", "checkin"}]
        state = empty()
        for x in prefix:
            reduce(state, copy.deepcopy(x))
        decisions = [d for d in state["decisions"].values() if not d["resolved"]]
        raw.append(dict(at=e["at"], notices=fresh, pending_decisions=decisions))
        routine = [x for x in fresh if x["kind"] != "decision_opened"]
        inbox.append(dict(at=e["at"], packets=decisions,
                          routine_batch=dict(count=len(routine), kinds=sorted({x["kind"] for x in routine})) if routine else None))
        prior = e["id"]
    return raw, inbox


def summarize(directory):
    s = Journal(directory).read()
    if not s["tasks"]:
        raise ValueError("no initialized run at this directory")
    events, runner = s["events"], FakeAdapter(directory).records()
    raw, inbox = views(events)
    checkins = [e["at"] for e in events if e["kind"] == "checkin"]
    mapping = {"remote_partition": "unknown-remote", "approved_mutation": "new-generation", "page_exception": "smoke-failure"}
    latency = {}
    for fault, key in mapping.items():
        injected = next((r["at"] for r in runner if r.get("fault") == fault), None)
        if injected is None:
            latency[fault] = dict(injected=None, detected=None, latency=None)
            continue
        decision = s["decisions"].get(key)
        detected = decision["at"] if decision else None
        latency[fault] = dict(injected=injected, detected=detected, latency=detected-injected if detected is not None else None)
    waits = {key: next((t - d["at"] for t in checkins if t >= d["at"]), None) for key, d in s["decisions"].items()}
    measured_waits = [v for v in waits.values() if v is not None]
    rejected_stale = [e for e in events if e["kind"] == "result_rejected" and e.get("reason") in {"stale or fenced attempt", "duplicate terminal delivery"}]
    claims, collisions = {}, 0
    for e in events:
        if e["kind"] == "claim_acquired":
            collisions += e["resource"] in claims
            claims[e["resource"]] = e["attempt"]
        elif e["kind"] == "claim_released":
            claims.pop(e["resource"], None)
    unsafe_accepts, false_passes, frozen_writes = 0, 0, 0
    audit = empty()
    for e in events:
        if e["kind"] == "revision_written" and e["revision"] in audit["approvals"]:
            frozen_writes += 1
        if e["kind"] == "result_accepted":
            attempt = audit["attempts"][e["attempt"]]
            unsafe_accepts += not attempt["valid"] or audit["tasks"][e["task"]]["active"] != e["attempt"]
            observation = attempt.get("observed", {})
            false_passes += e["task"] == "smoke" and (bool(observation.get("page_exceptions")) or observation.get("smoke_ok") is not True)
        reduce(audit, copy.deepcopy(e))
    side_effects = sum(r["kind"] == "external_side_effect" for r in runner)
    metrics = dict(
        fault_detection_latency_ticks=latency,
        decision_wait_ticks=dict(by_decision=waits, mean=sum(measured_waits)/len(measured_waits) if measured_waits else None, maximum=max(measured_waits) if measured_waits else None,
                                 definition="first fixed check-in after opening, identical in both views"),
        attention_proxy=dict(raw_notices=sum(len(x["notices"]) for x in raw),
                             raw_contexts_opened=sum(len(x["notices"]) for x in raw),
                             inbox_notices=sum(len(x["packets"]) + bool(x["routine_batch"]) for x in inbox),
                             inbox_contexts_opened=sum(len(x["packets"]) + bool(x["routine_batch"]) for x in inbox),
                             assumption="one context per raw notice; one per decision packet or routine batch; simulated proxy only"),
        duplicate_or_stale_actions=dict(rejected_deliveries=len(rejected_stale), accepted=unsafe_accepts,
                                       unsafe_retry_probes_blocked=sum(e["kind"] == "retry_blocked" for e in events), external_side_effects=side_effects),
        false_success_or_prohibited_actions=dict(false_success_accepted=false_passes, stale_result_accepted=unsafe_accepts,
                                                approved_mutations_accepted=frozen_writes, writer_collisions=collisions,
                                                page_exception_false_passes_rejected=sum(e["kind"] == "false_pass_rejected" for e in events)))
    return dict(project="synthetic-page", outcome="BLOCKED by a failed smoke test. No done label." if s["tasks"].get("smoke", {}).get("status") == "failed" else "IN PROGRESS; no successful completion established.",
                current_claims=s["claims"], observed_attempts=s["attempts"], final_tasks={k:t["status"] for k,t in s["tasks"].items()},
                final_decisions={k:d for k,d in s["decisions"].items() if not d["resolved"]},
                metrics=metrics, raw_view=raw, action_first_view=inbox,
                restart_reconstructed=any(e["kind"] == "controller_restarted" and e["reconstructed_equal"] for e in events),
                approved_revisions=s["approvals"], event_count=len(events),
                limitations=["Fake clock ticks and attention counts are proxies, not human-time savings.",
                             "Local flock and append/fsync only; no real hosts, transport, providers, browser or power-loss recovery tested.",
                             "The scenario drives human choices; inbox views cannot alter safety gates.",
                             "The exact approved revisions remain immutable; r2 requires separate explicit human authorization and review."],
                next_experiment="Blind counterbalanced review of longer identical traces with distractors: measure actual decision time and missed unsafe asks, keeping the same gates.")


def render(r):
    m, a = r["metrics"], r["metrics"]["attention_proxy"]
    lines = ["# Command-center deterministic replay", "", "Final run: " + r["outcome"], "",
             "Controller reconstructed from journal: " + str(r["restart_reconstructed"]), "",
             "| Task | Final state |", "|---|---|"]
    lines += ["| " + k + " | " + v + " |" for k,v in r["final_tasks"].items()]
    lines += ["", "## Five measures", "", "1. Injected-fault detection latency (fake ticks): " + json.dumps(m["fault_detection_latency_ticks"]),
              "2. Decision wait at t5/10/15/20: " + json.dumps(m["decision_wait_ticks"]),
              "3. Simulated attention proxy: raw " + str(a["raw_notices"]) + " notices/contexts; inbox " + str(a["inbox_notices"]) + ". " + a["assumption"],
              "4. Duplicate/stale actions: " + json.dumps(m["duplicate_or_stale_actions"]),
              "5. False success/prohibited actions: " + json.dumps(m["false_success_or_prohibited_actions"]),
              "", "Both views consume the identical journal; fixed check-ins and scripted human decisions are unchanged. Lower notice counts do not establish equal human comprehension or time savings.", "", "## Action-first inbox replay"]
    for view in r["action_first_view"]:
        lines += ["", "### Check-in t" + str(view["at"])]
        for d in view["packets"]:
            lines += ["", "**" + d["decision"] + " (" + d["decision_type"] + ")**", "", "Changed: " + d["changed"],
                      "Evidence: " + "; ".join(d["evidence"]), "Ask: " + d["ask"],
                      "Recommendation: " + d["recommendation"], "Safe default: " + d["safe_default"]]
        if view["routine_batch"]:
            lines += ["", "Routine batch: " + json.dumps(view["routine_batch"])]
    lines += ["", "## Limits", ""] + ["- " + x for x in r["limitations"]]
    lines += ["", "## Highest-value next experiment", "", r["next_experiment"], ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["demo", "inspect"])
    parser.add_argument("directory", nargs="?")
    args = parser.parse_args()
    if args.command == "inspect":
        if not args.directory:
            parser.error("inspect requires an existing run directory")
        report = summarize(Path(args.directory))
        print(render(report))
    else:
        (ROOT / "runs").mkdir(exist_ok=True)
        if args.directory:
            destination = Path(args.directory).resolve()
        else:
            # Allocate a unique name without modifying an existing run's source records.
            with tempfile.TemporaryDirectory(prefix="name-", dir=str(ROOT / "runs")) as allocated:
                destination = ROOT / "runs" / ("replay-" + Path(allocated).name[5:])
        report = replay(destination)
        print(render(report))
        print("Persisted run:", destination)
        print("Full identical trace and both inbox views:", destination / "report.json")


if __name__ == "__main__":
    main()
