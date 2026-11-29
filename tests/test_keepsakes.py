"""An owner-granted keepsake trims the owner's message instead of expiring its memory."""

import json

import pytest

from companion import keepsakes, owner_input
from companion.contracts import Candidate
from companion.memory_authority import source_allowed
from companion.owner_authority_protocol import KeepsakePolicy
from tests.support.owner_input import captured, inbound

TEXT = "synthetic owner input"


def kept_memory(core, tmp_path, *, keepsake=True, importance=0.95, max_excerpt_chars=120,
                retention_days=None):
    core.settings.memory_enabled = True
    core.settings.raw_event_retention_days = 3
    capture, _ = captured(core, tmp_path, purposes=["chat", "memory"],
                          memory_scope="owner_private", source_retention_days=3,
                          **({"keepsake": KeepsakePolicy(max_excerpt_chars=max_excerpt_chars,
                              retention_days=retention_days).model_dump()} if keepsake else {}))
    owner_input.approve(core.store, core.settings, core.clock, capture)
    core.ingest(inbound(core, capture), "keepsake-source")
    with core.store.transaction(control_write=True):
        memory_id = core.memory.add(Candidate(
            subject="user", kind="fact", fact_key="synthetic", content="主人说过 synthetic input",
            evidence_event_id=capture.event_id, evidence_quote=TEXT), core.clock(),
            confirmed=True)
    core.store.execute("UPDATE memories SET importance=%s WHERE memory_id=%s",
                       (importance, memory_id))
    core.store.execute("UPDATE events SET memory_processed=1")
    core.store.execute("UPDATE jobs SET state='SUCCEEDED'")
    return memory_id, capture.event_id


def allowed(core, event_id, purpose):
    return source_allowed(core.store, core.settings, core.clock, event_id, purpose)


def test_granted_salient_memory_keeps_an_excerpt_past_retention(core, tmp_path):
    memory_id, event_id = kept_memory(core, tmp_path)
    assert allowed(core, event_id, "memory")
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    row = core.store.one("SELECT * FROM keepsakes")
    assert (row["event_id"], row["memory_id"], row["reason"], row["until"]) == (
        event_id, memory_id, "SALIENCE", None)
    event = core.store.one("SELECT body_json, redacted FROM events WHERE event_id=%s",
                           (event_id,))
    body = json.loads(event["body_json"])
    assert event["redacted"] == 0 and body["text"] == TEXT
    assert body["keepsake"]["excerpt_sha256"] == keepsakes.digest(TEXT)
    assert core.store.one("SELECT status, confidence FROM memories WHERE memory_id=%s",
                          (memory_id,)) == {"status": "CONFIRMED", "confidence": 1.0}
    assert allowed(core, event_id, "memory")
    assert not allowed(core, event_id, "chat")
    assert core.store.one("SELECT COUNT(*) n FROM audit_log WHERE action='memory.keepsake_kept'"
                          )["n"] == 1
    core.clock.advance(86400)
    core.expire_raw_events()  # A kept message is not selected again.
    assert core.store.one("SELECT COUNT(*) n FROM keepsakes")["n"] == 1


@pytest.mark.parametrize(("keepsake", "importance"), [(False, 0.95), (True, 0.5)])
def test_without_a_grant_or_salience_the_memory_expires_as_before(
    core, tmp_path, keepsake, importance,
):
    memory_id, event_id = kept_memory(core, tmp_path, keepsake=keepsake, importance=importance)
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    assert core.store.rows("SELECT * FROM keepsakes") == []
    assert core.store.one("SELECT redacted FROM events WHERE event_id=%s",
                          (event_id,))["redacted"] == 1
    assert core.store.one("SELECT confidence FROM memories WHERE memory_id=%s",
                          (memory_id,))["confidence"] == 0


def test_forgetting_the_memory_removes_the_keepsake(core, tmp_path):
    memory_id, event_id = kept_memory(core, tmp_path)
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    core.memory.decide(memory_id, "forget", core.clock())
    assert core.store.rows("SELECT * FROM keepsakes") == []
    assert core.store.one("SELECT redacted FROM events WHERE event_id=%s",
                          (event_id,))["redacted"] == 1


def test_retention_persists_a_supported_window_and_exact_replay_hash(core, tmp_path):
    memory_id, event_id = kept_memory(core, tmp_path, max_excerpt_chars=16)
    core.store.execute("UPDATE memories SET content='input' WHERE memory_id=%s", (memory_id,))
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    [entry] = core.ledger.read()[-1]["keepsakes"]
    body = json.loads(core.store.one("SELECT body_json FROM events WHERE event_id=%s",
                                     (event_id,))["body_json"])
    assert body["text"] in TEXT and "input" in body["text"] and len(body["text"]) <= 16
    assert entry["excerpt_sha256"] == keepsakes.digest(body["text"])
    assert allowed(core, event_id, "memory")


def test_custody_failure_preserves_existing_keepsake_and_expires_ordinary_input(core, tmp_path):
    from pathlib import Path

    from companion import owner_authority
    from companion.owner_authority_protocol import AuthorityStop

    memory_id, event_id = kept_memory(core, tmp_path)
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    authority = owner_authority.current(core.store, core.settings, core.clock).authority.as_dict()
    core.store.execute(
        "INSERT INTO events(event_id,source_event_id,schema_version,source,conversation_id,"
        "actor_id,event_type,occurred_at,ingested_at,privacy_scope,body_json,trace_id) "
        "SELECT 'evt_ordinary','source-ordinary',schema_version,source,conversation_id,actor_id,"
        "event_type,occurred_at,ingested_at,privacy_scope,'{}',trace_id FROM events "
        "WHERE event_id=%s",
        (event_id,))
    journal = Path(core.settings.paid_model.journal_path)
    offline = journal.with_suffix(".offline")
    journal.rename(offline)
    try:
        assert core.expire_raw_events() == 1
        assert core.ledger.read()[-1]["event_ids"] == ["evt_ordinary"]
        assert core.store.one("SELECT memory_id FROM keepsakes") == {"memory_id": memory_id}
        assert core.store.one("SELECT redacted FROM events WHERE event_id=%s",
                              (event_id,))["redacted"] == 0
    finally:
        offline.rename(journal)
    assert allowed(core, event_id, "memory")
    owner_authority.stop(core.store, core.settings, core.clock,
                         AuthorityStop(operation_id="stop-keepsake-authority", authority=authority))
    core.expire_raw_events()
    assert core.store.rows("SELECT memory_id FROM keepsakes") == []
    assert core.store.one("SELECT redacted FROM events WHERE event_id=%s",
                          (event_id,))["redacted"] == 1


@pytest.mark.parametrize("end", ["stop", "restore", "policy_expiry", "revoke"])
def test_local_pause_preserves_keepsake_until_a_durable_end(core, tmp_path, end):
    from datetime import datetime, timedelta

    from companion import owner_authority
    from companion.contracts import CoreError
    from companion.owner_authority_protocol import AuthorityStop
    from tests.support.owner_authority import activate

    _, event_id = kept_memory(core, tmp_path)
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    view = owner_authority.current(core.store, core.settings, core.clock)
    if end == "policy_expiry":
        activate(core, view.policy.model_copy(update={
            "expires_at": datetime.fromisoformat(core.clock()) + timedelta(days=1)}),
            revision=view.authority.revision, operation="short-approval")
    core.settings.owner_runtime.mode = "OFF"
    assert core.expire_raw_events() == 0
    with pytest.raises(CoreError, match="OWNER_AUTHORITY_DISABLED"):
        allowed(core, event_id, "memory")
    if end == "stop":
        owner_authority.stop(core.store, core.settings, core.clock, AuthorityStop(
            operation_id="pause-then-stop", authority=view.authority.as_dict()))
    elif end == "restore":
        with core.store.transaction(control_write=True):
            owner_authority.restore(core.store)
    elif end == "policy_expiry":
        core.clock.advance(86400)
    else:
        core.settings.owner_runtime.mode = "ENABLED"
        activate(core, view.policy.model_copy(update={"keepsake": None}),
                 revision=view.authority.revision, operation="revoke-keepsakes")
    assert core.expire_raw_events() == 1
    assert core.store.one("SELECT redacted FROM events WHERE event_id=%s",
                          (event_id,))["redacted"] == 1


@pytest.mark.parametrize(("original", "revised"), [(None, 5), (5, None)])
def test_existing_keepsake_expires_at_earlier_limit(core, tmp_path, original, revised):
    from companion import owner_authority
    from tests.support.owner_authority import activate

    _, event_id = kept_memory(core, tmp_path, retention_days=original)
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    view = owner_authority.current(core.store, core.settings, core.clock)
    updated = view.policy.model_copy(update={"keepsake": KeepsakePolicy(retention_days=revised)})
    activate(core, updated, revision=view.authority.revision, operation="change-keepsake-limit")
    core.settings.raw_event_retention_days = 30
    assert core.expire_raw_events() == 0
    core.clock.advance(86400)
    assert core.expire_raw_events() == 1
    assert core.store.one("SELECT redacted FROM events WHERE event_id=%s",
                          (event_id,))["redacted"] == 1


@pytest.mark.parametrize("complete", [False, True])
def test_old_unsupported_keepsake_expires_without_substituting_new_text(
    core, tmp_path, monkeypatch, complete,
):
    from companion.erasure import CONTRACT_KEY
    from companion.store import after, encode

    memory_id, event_id = kept_memory(core, tmp_path)
    core.store.execute("UPDATE memories SET content='input' WHERE memory_id=%s", (memory_id,))
    core.clock.advance(4 * 86400)
    old_cut = TEXT[:16].strip()
    entry = {"event_id": event_id, "memory_id": memory_id, "reason": "SALIENCE",
             "excerpt_sha256": keepsakes.digest(old_cut), "limit": 16, "until": None}
    now = core.clock()
    with core.store.transaction(control_write=True), monkeypatch.context() as patch:
        if complete:
            # Represent an old snapshot which had already applied this exact ledger entry.
            marker = {"memory_id": memory_id, "excerpt_sha256": entry["excerpt_sha256"]}
            core.store.execute("UPDATE events SET body_json=%s WHERE event_id=%s",
                               (encode({"text": old_cut, "keepsake": marker}), event_id))
            core.store.insert("keepsakes", event_id=event_id, memory_id=memory_id, kept_at=now,
                              reason="SALIENCE", excerpt_sha256=entry["excerpt_sha256"])
            patch.setattr(core.ledger, "apply", core.ledger.record_complete)
            core.store.execute("UPDATE runtime_meta SET value='legacy' WHERE key=%s",
                               (CONTRACT_KEY,))
        core.ledger.expire_events(core.store, [], now, retention_cutoff=after(now, -3*86400),
                                  keepsakes=[entry])
    core.ledger.replay(core.store)
    assert core.store.one("SELECT body_json,redacted FROM events WHERE event_id=%s",
                          (event_id,)) == {"body_json": "{}", "redacted": 1}
    assert core.store.rows("SELECT memory_id FROM keepsakes") == []
    assert core.store.one("SELECT confidence FROM memories WHERE memory_id=%s",
                          (memory_id,))["confidence"] == 0


def test_replay_trims_the_same_excerpt_and_expires_on_mismatch(core, tmp_path):
    memory_id, event_id = kept_memory(core, tmp_path)
    entry = {"event_id": event_id, "memory_id": memory_id, "reason": "SALIENCE",
             "excerpt_sha256": keepsakes.digest(TEXT), "limit": 120, "until": None}
    with core.store.transaction(control_write=True):
        assert keepsakes.apply(core.store, [entry], core.clock()) == ({event_id}, set(), set())
        # Re-applying to the already trimmed body is a no-op with the same result.
        assert keepsakes.apply(core.store, [entry], core.clock()) == ({event_id}, set(), set())
        wrong = {**entry, "excerpt_sha256": "0" * 64}
        assert keepsakes.apply(core.store, [wrong], core.clock()) == (set(), {event_id}, set())


def test_capacity_reports_held_keepsakes_under_a_grant_only(core, tmp_path):
    assert keepsakes.capacity(core.store, core.settings, core.clock) is None
    kept_memory(core, tmp_path)
    core.clock.advance(4 * 86400)
    core.expire_raw_events()
    assert keepsakes.capacity(core.store, core.settings, core.clock) == {
        "held": 1, "max_items": 10000}


@pytest.mark.parametrize("legacy", [False, True])
def test_one_message_can_keep_only_one_memory_and_review_the_other(core, tmp_path, legacy):
    from companion.store import after

    winner, event_id = kept_memory(core, tmp_path)
    with core.store.transaction(control_write=True):
        other = core.memory.add(Candidate(
            subject="user", kind="fact", fact_key="owner_input", content="主人提到了 owner",
            evidence_event_id=event_id, evidence_quote="owner"), core.clock(), confirmed=True)
        core.store.execute("UPDATE memories SET importance=0.91 WHERE memory_id=%s", (other,))
    core.clock.advance(4 * 86400)
    if legacy:
        now = core.clock()
        entry = {"event_id": event_id, "reason": "SALIENCE",
                 "excerpt_sha256": keepsakes.digest(TEXT), "limit": 120, "until": None}
        with core.store.transaction(control_write=True):
            core.ledger.expire_events(core.store, [], now, retention_cutoff=after(now, -3*86400),
                                      keepsakes=[{**entry, "memory_id": winner},
                                                 {**entry, "memory_id": other}])
    else:
        core.expire_raw_events()
        assert [item["memory_id"] for item in core.ledger.read()[-1]["keepsakes"]] == [winner]
    assert core.store.rows("SELECT memory_id FROM keepsakes") == [{"memory_id": winner}]
    assert core.store.rows("SELECT memory_id FROM memory_evidence") == [{"memory_id": winner}]
    assert core.store.one("SELECT confidence,needs_review FROM memories WHERE memory_id=%s",
                          (other,)) == {"confidence": 0, "needs_review": 1}
    assert allowed(core, event_id, "memory")
    if legacy:
        # Old COMPLETE projections left the displaced memory confirmed without evidence.
        core.store.execute("UPDATE memories SET confidence=1,status='CONFIRMED',needs_review=0 "
                           "WHERE memory_id=%s", (other,))
        core.ledger.replay(core.store)
        assert core.store.one("SELECT confidence FROM memories WHERE memory_id=%s",
                              (other,))["confidence"] == 0
