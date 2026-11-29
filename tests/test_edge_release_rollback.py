"""Offline Compose transitions for an EDGE candidate and its pinned rollback."""

import json
import sys
from copy import deepcopy
from types import SimpleNamespace

import pytest

from scripts import edge_release as edge
from tests.test_rolling_worker_release import NEW, OLD, row


@pytest.mark.parametrize("bad_rollback", [False, True])
def test_failed_reader_roll_preserves_ui_and_verifies_original_image(
        tmp_path, monkeypatch, bad_rollback):
    live = {name: row(name, StartedAt="before") for name in ("ui", "reader")}
    plan = {"class": "EDGE", "services": {name: {"image": OLD} for name in live},
            "changes": {name: {"from": OLD, "to": NEW, "services": [name]} for name in live}}
    plan_path, output = tmp_path / "plan.json", tmp_path / "roll"
    plan_path.write_text(json.dumps(plan), "utf8")
    monkeypatch.setattr(sys, "argv", ["edge", "--plan", str(plan_path), "--output", str(output),
                                     "--target", "ui=target", "--target", "reader=target"])
    monkeypatch.setattr(edge.release_plan, "image_id", lambda _: NEW)
    monkeypatch.setattr(edge.rolling, "inspect", lambda _: deepcopy(live))
    monkeypatch.setattr(edge, "version", lambda r: {"image": r["Image"]})
    recreated, stopped = [], []

    def docker(*args, **kwargs):
        if args[0] == "compose":
            assert "--force-recreate" in args and "--no-build" in args and "never" in args
            service = args[-1]
            override = json.loads((output / "compose.edge.json").read_text())["services"]
            # The production Compose tag was promoted to NEW during the first replacement.
            image = override.get(service, {"image": NEW})["image"]
            live[service] = row(service, image, StartedAt=str(len(recreated)))
            live[service]["Id"] = service + "-" + str(len(recreated))
            recreated.append((service, image))
        elif args[0] == "stop":
            previous = next(r for r in live.values() if r["Id"] == args[-1])
            previous["State"].update(Running=False, ExitCode=0, FinishedAt="finished")
            stopped.append(previous["Id"])
        elif args[0] == "inspect":
            item = next(r for r in live.values() if r["Id"] == args[-1])
            return SimpleNamespace(stdout=json.dumps([item]))
        else:
            pytest.fail(f"Unexpected Docker operation {args}")

    def steady(seconds):
        assert seconds == edge.STEADY_SECONDS
        if recreated[-1] == ("reader", NEW) or (bad_rollback and recreated[-1] == ("reader", OLD)):
            live["reader"]["State"]["Health"] = {"Status": "unhealthy"}

    monkeypatch.setattr(edge.rolling, "docker", docker)
    monkeypatch.setattr(edge.time, "sleep", steady)
    assert edge.main() == 2
    ui, reader = json.loads((output / "receipt.json").read_text())["steps"]
    assert ui["result"] == "REPLACED" and reader["result"] == "FAILED"
    assert recreated == [("ui", NEW), ("reader", NEW), ("reader", OLD)]
    assert stopped == ["ui-id", "reader-id", "reader-1"]
    assert json.loads((output / "compose.edge.json").read_text())["services"] == {
        "reader": {"image": OLD}, "ui": {"image": NEW}}
    evidence = reader["rollback_evidence"]
    assert evidence["pinned_image"] == OLD
    if bad_rollback:
        assert reader["rollback"] == "STOP_RELEASE_REQUIRED"
        assert "stay ready" in reader["rollback_error"]
        assert "verified_at" not in evidence
    else:
        assert reader["rollback"] == "OLD_IMAGE_RUNNING" and evidence["image"] == OLD
        assert evidence["container"] == live["reader"]["Id"] and evidence["verified_at"]


@pytest.mark.parametrize("change", ["Id", "Image", "StartedAt", "Health", "config"])
def test_ready_requires_same_instance_health_and_configuration_through_steady(monkeypatch, change):
    old = row("reader", StartedAt="before")
    fresh = row("reader", NEW, StartedAt="after")
    fresh["Id"] = "new"
    last = deepcopy(fresh)
    if change in {"Id", "Image"}:
        last[change] = "different"
    elif change == "config":
        last["Config"]["Env"] = []
    else:
        last["State"][change] = {"Status": "unhealthy"} if change == "Health" else "restart"
    inspected = iter((fresh, last))
    monkeypatch.setattr(edge.rolling, "inspect", lambda _: {"reader": next(inspected)})
    monkeypatch.setattr(edge.time, "sleep", lambda _: None)
    with pytest.raises(RuntimeError, match="stay ready|configuration changed"):
        edge.wait_ready("p", "reader", "reader", NEW, old, None)


def test_bridge_readiness_requires_current_container_to_own_exclusive_lock(tmp_path, monkeypatch):
    bridge = row("bridge", NEW, StartedAt="new-start")
    monkeypatch.setattr(edge.rolling, "docker", lambda *a, **k: SimpleNamespace(
        returncode=0, stdout="PID\n 42\n 43\n"))
    monkeypatch.setattr(edge.Path, "read_text", lambda *_: "synthetic kernel lock records")
    holder = [72]
    def holders(path, records, *, exclusive):
        assert path == tmp_path / "instance.lock" and exclusive
        return holder
    monkeypatch.setattr(edge.rolling, "lock_holders", holders)
    monkeypatch.setattr(edge, "events", lambda cid, kind, since: [kind] if
                        cid == bridge["Id"] and since == "new-start" else [])
    custody = {"state": "ACTIVE"}
    monkeypatch.setattr(edge, "custody", lambda _: custody)
    assert not edge.check_ready("bridge", bridge, tmp_path)
    holder[:] = [43]
    assert edge.check_ready("bridge", bridge, tmp_path)
    custody["stop_requested"] = True
    assert not edge.check_ready("bridge", bridge, tmp_path)


@pytest.mark.parametrize("candidate", ["running", "missing", "abnormal_exit"])
def test_bridge_rollback_stops_on_uncertain_custody(tmp_path, monkeypatch, candidate):
    old = row("bridge", StartedAt="original")
    new = row("bridge", NEW, StartedAt="candidate", ExitCode=3)
    new["Id"] = "failed"
    new["State"]["Running"] = candidate == "running"
    present = {} if candidate == "missing" else {"bridge": new}
    monkeypatch.setattr(edge.rolling, "inspect", lambda _: present)
    monkeypatch.setattr(edge, "data_dir", lambda _: tmp_path)
    monkeypatch.setattr(edge, "custody", lambda _: {"state": "ACTIVE", "unsettled_sends": 1})
    monkeypatch.setattr(edge, "lock_held", lambda _: False)
    monkeypatch.setattr(edge.rolling, "docker", lambda *a, **k: pytest.fail("Unsafe Docker action"))
    override = tmp_path / "override.json"
    with pytest.raises(RuntimeError, match="reconcile|reconciliation"):
        edge.restore("p", "bridge", "bridge", old, override, {"bridge": NEW}, {})
    assert not override.exists()
