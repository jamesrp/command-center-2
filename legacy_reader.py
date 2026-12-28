"""Read-only projection of pre-v2 demo records. No legacy command executor."""
import copy

def project(events):
    s = dict(version=len(events), project=None, workstreams={}, work_items={}, sessions={}, attempts={},
             artifacts={}, current_revision=None, decisions={}, evidence={}, reviewability={},
             approvals={}, merges={}, activations={}, references={}, draft=None)
    for e in events:
        k = e["kind"]
        if not k.startswith("cc_"):
            continue
        if k == "cc_project_created":
            for field in ("project", "workstreams", "work_items", "sessions", "attempts", "references"):
                s[field] = copy.deepcopy(e[field])
        elif k == "cc_artifact_proposed":
            a = copy.deepcopy(e["artifact"])
            s["artifacts"][a["id"]] = a
            s["current_revision"] = a["id"]
        elif k == "cc_decision_opened":
            s["decisions"][e["decision"]["id"]] = dict(copy.deepcopy(e["decision"]), status="pending")
        elif k == "cc_decision_superseded":
            s["decisions"][e["decision"]].update(status="superseded", superseded_by=e["replacement"], supersession_reason=e["reason"])
        elif k == "cc_decision_responded":
            s["decisions"][e["decision"]].update(status=e["response"], response_reason=e["reason"])
            if e["response"] == "approved":
                s["approvals"][e["revision"]] = dict(decision=e["decision"], fingerprint=e["fingerprint"], actor="local mock human")
        elif k == "cc_evidence_recorded":
            s["evidence"][e["evidence"]["id"]] = copy.deepcopy(e["evidence"])
        elif k == "cc_reviewability_recorded":
            s["reviewability"][e["revision"]] = copy.deepcopy(e["review"])
        elif k == "cc_mock_merged":
            s["merges"].setdefault(e["revision"], []).append(e["pr"])
        elif k == "cc_mock_activated":
            s["activations"][e["revision"]] = True
        elif k == "cc_draft_saved":
            s["draft"] = copy.deepcopy(e["draft"])
        elif k == "cc_session_created":
            s["sessions"][e["session"]["id"]] = copy.deepcopy(e["session"])
        elif k == "cc_attempt_launched":
            a = copy.deepcopy(e["attempt"])
            s["attempts"][a["id"]] = a
            s["sessions"][a["session"]]["attempts"].append(a["id"])
        elif k == "cc_attempt_observed":
            s["attempts"][e["attempt"]].update(copy.deepcopy(e["observation"]))
    s["tpm"] = None  # Legacy forecast projections are not current scenario facts.
    return s
