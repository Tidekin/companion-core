"""Owner-only moments keep Life's exact wording, its fences and native erasure."""

import json

import pytest
from pydantic import ValidationError

from companion import moments
from companion.life_protocol import LifeShadowApproval
from companion.store import after
from tests.support.life_expression_consumption import (
    close_provider_clients as close_provider_clients,
)
from tests.support.moments import moment_ready, seed_moment
from tests.support.owner_console import client as client
from tests.support.owner_console import login

TEXT = "这段关于恒星颜色的介绍让我想再弄懂光谱与温度的关系。"


def test_automatic_moment_keeps_the_settled_wording_once_without_a_model_call(core, tmp_path):
    job, _, _, source = moment_ready(core, tmp_path)
    usage, calls = core.store.rows("SELECT * FROM model_usage"), list(core.model.calls)
    assert core.life_topics.consume_due(diary=core.diary)
    assert not core.life_topics.consume_due(diary=core.diary)
    [row] = core.store.rows("SELECT * FROM moments")
    assert (row["text"], row["state"], row["trigger"], row["source_job_id"]) == (
        TEXT, "PUBLISHED", "LIFE", job)
    assert source in json.loads(row["source_event_ids_json"])
    assert core.store.rows("SELECT * FROM model_usage") == usage and core.model.calls == calls
    assert core.store.rows("SELECT * FROM outbox") == []
    assert [item["text"] for item in moments.items(core.store)] == [TEXT]


@pytest.mark.parametrize("fence", ["quiet", "limit"])
def test_quiet_hours_and_daily_limit_hold_the_moment_back(core, tmp_path, fence):
    moment_ready(core, tmp_path)
    if fence == "quiet":
        core.settings.quiet_start, core.settings.quiet_end = 0, 23
    else:
        core.settings.moments_daily_limit = 0
    assert not core.life_topics.consume_due(diary=core.diary)
    assert core.store.rows("SELECT * FROM moments") == []


@pytest.mark.parametrize(("previous", "can_publish"), [
    ("2026-10-18T15:59:59.999999+00:00", True),
    ("2026-10-18T16:00:00.000000+00:00", False),
    ("2026-10-18T18:00:00.000000+00:00", False),
])
def test_daily_limit_uses_the_owner_local_midnight(core, tmp_path, previous, can_publish):
    moment_ready(core, tmp_path)
    core.settings.moments_daily_limit = 1
    assert core.settings.timezone == "Asia/Shanghai"
    prior = seed_moment(core, TEXT)
    core.store.execute("UPDATE moments SET created_at=%s WHERE moment_id=%s", (previous, prior))
    assert bool(core.life_topics.consume_due(diary=core.diary)) is can_publish
    assert len(moments.items(core.store)) == 1 + int(can_publish)


def test_hide_forget_and_source_erasure(core, tmp_path):
    _, _, _, source = moment_ready(core, tmp_path)
    core.life_topics.consume_due(diary=core.diary)
    moment_id = core.store.one("SELECT moment_id FROM moments")["moment_id"]
    assert moments.set_hidden(core.store, moment_id, True, core.clock())["state"] == "HIDDEN"
    assert moments.items(core.store) == []
    assert len(moments.items(core.store, include_hidden=True)) == 1
    moments.set_hidden(core.store, moment_id, False, core.clock())
    with core.store.transaction(control_write=True):
        core.ledger.expire_events(core.store, [source], core.clock())
    row = core.store.one("SELECT * FROM moments")
    assert (row["state"], row["text"]) == ("ERASED", "")
    with pytest.raises(Exception, match="MOMENT_NOT_FOUND"):
        moments.forget(core.store, core.ledger, moment_id, core.clock())


def test_owner_forget_goes_through_the_ledger(core, tmp_path):
    from companion.privacy import epoch

    moment_ready(core, tmp_path)
    core.life_topics.consume_due(diary=core.diary)
    moment_id = core.store.one("SELECT moment_id FROM moments")["moment_id"]
    with core.store.transaction(control_write=True):
        assert moments.forget(core.store, core.ledger, moment_id, core.clock())["state"] == "ERASED"
    assert core.store.one("SELECT state, text FROM moments") == {"state": "ERASED", "text": ""}
    record = [r for r in core.ledger.read()[1:] if r.get("target_type") == "moment"]
    assert [r["memory_id"] for r in record] == [moment_id]
    after_forget = epoch(core.store)
    core.ledger.initialize(core.store)
    core.ledger.replay(core.store)
    assert epoch(core.store) == after_forget


def test_life_scope_rejects_an_automatic_moment_without_its_destination(core):
    with pytest.raises(ValidationError):
        LifeShadowApproval(scope="owner_private_life_shadow_v1", authorization_sha256="c" * 64,
                           conversation_id="conv", source_event_ids=["evt_source"],
                           purposes=["PRIVATE_DIARY"],
                           expires_at=after(core.clock(), 86400), max_items=2,
                           automatic_actions=["moment.save"])


def test_console_lists_hides_and_forgets_moments(client, core, tmp_path):
    moment_ready(core, tmp_path)
    core.life_topics.consume_due(diary=core.diary)
    headers = login(client)
    [item] = client.get("/v1/console/moments").json()["items"]
    assert (item["text"], item["state"], item["trigger"]) == (TEXT, "PUBLISHED", "LIFE")
    path = f"/v1/console/moments/{item['id']}"
    hidden = client.post(path + "/visibility", json={"hidden": True}, headers=headers)
    assert hidden.status_code == 200, hidden.text
    assert client.get("/v1/console/moments").json()["items"][0]["state"] == "HIDDEN"
    forgot = client.post(path + "/forget", json={},
                         headers={**headers, "Idempotency-Key": "forget-moment"})
    assert forgot.status_code == 200 and forgot.json()["state"] == "ERASED"
    assert client.get("/v1/console/moments").json()["items"] == []


@pytest.mark.parametrize(("importance", "trigger"), [(0.95, "MEMORY"), (0.5, "LIFE")])
def test_a_moment_about_something_important_is_tagged_the_same_day(
    core, tmp_path, importance, trigger,
):
    _, _, _, source = moment_ready(core, tmp_path)
    # Only the evidence link and her rating matter here; extraction is tested elsewhere.
    memory_id = "mem_" + "a" * 32
    now = core.clock()
    core.store.insert("memories", memory_id=memory_id, subject="user", kind="fact",
                      content="主人的生日是三月五号", status="CONFIRMED", origin="user_confirmed",
                      confidence=1.0, importance=importance, privacy_scope="private",
                      created_at=now, updated_at=now, fact_key="birthday", needs_review=0)
    core.store.execute("INSERT INTO memory_evidence VALUES (%s, %s, 1, %s)",
                       (memory_id, source, now))
    assert core.life_topics.consume_due(diary=core.diary)
    assert core.store.one("SELECT trigger FROM moments")["trigger"] == trigger
