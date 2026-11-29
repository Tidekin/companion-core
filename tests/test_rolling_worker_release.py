"""Rolling worker release: plan checks, lock parsing and the image-only override."""

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import release_plan
from scripts import rolling_worker_release as rolling

OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64


def row(service, image=OLD, **state):
    return {"Id": service + "-id", "Image": image,
            "Config": {"Labels": {"com.docker.compose.service": service,
                                  "com.docker.compose.project": "companion-main",
                                  rolling.CONFIG_LABEL: "/srv/a.json,/srv/b.json",
                                  rolling.WORKDIR_LABEL: "/srv"},
                       "Env": ["B=2", "A=1"], "User": "10001", "Cmd": ["worker"],
                       "Entrypoint": ["/app/.venv/bin/python", "-m", "companion"]},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"},
                           "NetworkMode": "companion-main_default"},
            "Mounts": [{"Type": "bind", "Source": "/data", "Destination": "/data",
                        "RW": True}],
            "State": {"Running": True, **state}, "RestartCount": 0}


def rows():
    names = ("companion-api", "companion-worker", "companion-life-worker",
             "companion-content-worker", "bridge")
    return {name: row(name, OLD if name != "bridge" else "sha256:" + "c" * 64)
            for name in names}


def plan(**overrides):
    current = rows()
    value = {"class": "R", "changes": {"core": {"from": OLD, "to": NEW,
                                                "services": sorted(current)}},
             "services": {name: {"image": item["Image"]} for name, item in current.items()}}
    value.update(overrides)
    return value


def test_rolling_turns_a_core_only_release_into_r():
    probe = {"migration": {"needed": False},
             "before": {"schema": "0052", "blockers": []}, "authority": {"state": "ACTIVE"}}
    assert release_plan.classify({"core": {}}, probe)[0] == "A"
    assert release_plan.classify({"core": {}}, probe, rolling=True)[0] == "R"
    # Bridge, Reader or UI changes still need the STOP procedure.
    assert release_plan.classify({"core": {}, "bridge": {}}, probe, rolling=True)[0] == "A"
    migrating = {**probe, "migration": {"needed": True, "ok": True, "seconds": 1},
                 "after": {"schema": "0053", "blockers": []}}
    assert release_plan.classify({"core": {}}, migrating, rolling=True)[0] == "B"
    drifted = {**probe, "authority": {"state": "ACTIVE",
                                      "policy_problem": "OWNER_AUTHORITY_PAID_POLICY_CHANGED"}}
    assert release_plan.classify({"core": {}}, drifted, rolling=True)[0] == "C"


def test_plan_services_rolls_workers_in_order_and_never_the_api():
    assert rolling.plan_services(plan(), rows(), NEW) == [
        "companion-content-worker", "companion-life-worker", "companion-worker"]


@pytest.mark.parametrize("change", ["class", "image", "drift", "extra"])
def test_plan_services_refuses_a_stale_or_wrong_plan(change):
    value, current, image = plan(), rows(), NEW
    if change == "class":
        value["class"] = "A"
    elif change == "image":
        image = "sha256:" + "d" * 64
    elif change == "drift":
        current["companion-worker"]["Image"] = "sha256:" + "e" * 64
    else:
        value["changes"]["bridge"] = {"from": "x", "to": "y", "services": ["bridge"]}
    with pytest.raises(ValueError):
        rolling.plan_services(value, current, image)


def test_effective_config_ignores_order_but_not_values():
    old, new = row("companion-worker"), row("companion-worker", NEW)
    new["Config"]["Env"] = ["A=1", "B=2"]
    assert rolling.effective(old) == rolling.effective(new)
    new["Config"]["Env"] = ["A=1", "B=3"]
    assert rolling.effective(old) != rolling.effective(new)


def test_override_changes_only_rolled_images(tmp_path):
    path = tmp_path / "override.json"
    rolling.write_override(path, {"companion-worker": NEW})
    assert json.loads(path.read_text()) == {"services": {"companion-worker": {"image": NEW}}}
    assert rolling.compose(row("companion-worker"), path) == [
        "compose", "-p", "companion-main", "--project-directory", "/srv",
        "-f", "/srv/a.json", "-f", "/srv/b.json", "-f", str(path)]


@pytest.fixture
def host_locks(monkeypatch):
    original_read = Path.read_text

    def read(path, *args, **kwargs):
        return "synthetic locks" if path == Path("/proc/locks") else original_read(
            path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)


@pytest.mark.parametrize("case", ["ready", "not_ready", "unclean_stop", "exited"])
def test_rollback_stops_candidate_pins_previous_image_and_checks_worker(
    tmp_path, monkeypatch, host_locks, case,
):
    service = "companion-worker"
    old = row(service)
    current = row(service, NEW, Running=case != "exited", ExitCode=1, FinishedAt="before-rollback")
    current["Id"] = "failed-candidate"
    override = tmp_path / "rolling.json"
    images = {service: NEW, "companion-content-worker": NEW}
    calls = []
    step = {"unknown_after_stop": 0}
    snapshot = dict(authority=[1, "ACTIVE"], unknown=1, jobs={}, deliveries={})
    snapshots = iter((snapshot, {**snapshot, "unknown": 2}))
    monkeypatch.setattr(rolling, "inspect", lambda _: {service: current,
                                                       "companion-api": row("companion-api")})
    monkeypatch.setattr(rolling, "lock_holders", lambda *_: [])
    monkeypatch.setattr(rolling, "ledger", lambda _: next(snapshots))

    def docker(*args, **kwargs):
        if args[0] == "stop":
            assert args == ("stop", "--time", str(rolling.GRACE_SECONDS), "failed-candidate")
            calls.append("stop")
            return
        if args[0] == "inspect":
            assert args[1] == "failed-candidate"
            return SimpleNamespace(stdout=json.dumps([{"State": {
                "Running": False, "ExitCode": 1 if case == "unclean_stop" else 0,
                "FinishedAt": "mock-stop"}}]))
        assert "--force-recreate" in args
        resolved = json.loads(override.read_text())["services"]
        assert resolved[service]["image"] == OLD
        assert resolved["companion-content-worker"]["image"] == NEW
        calls.append("recreate")

    def wait(project, name, image, state_directory, previous):
        assert (name, image, state_directory, previous) == (service, OLD, tmp_path, old)
        calls.append("check")
        if case == "not_ready":
            raise RuntimeError("worker did not stay up")
        return {"Id": "recovered", "Image": OLD}

    monkeypatch.setattr(rolling, "docker", docker)
    monkeypatch.setattr(rolling, "wait_started", wait)
    if case in {"ready", "exited"}:
        rolling.restore("test", service, old, tmp_path, override, images, step)
        assert (step["rollback"], step["rollback_container"], step["rollback_image"]) == (
            "OLD_IMAGE", "recovered", OLD)
        assert calls == ([] if case == "exited" else ["stop"]) + ["recreate", "check"]
    else:
        with pytest.raises(RuntimeError, match="did not stay up|did not stop cleanly"):
            rolling.restore("test", service, old, tmp_path, override, images, step)
        assert "rollback" not in step
        assert calls == (["stop"] if case == "unclean_stop" else ["stop", "recreate", "check"])
    candidate = step["rollback_candidate"]
    assert "MODEL_COST_UNKNOWN_CHANGED_DURING_CANDIDATE" in candidate["warnings"]
    if case != "exited":
        assert candidate["unknown_before"] == 1 and candidate["unknown_after_stop"] == 2
        assert "MODEL_COST_UNKNOWN_CHANGED" in candidate["warnings"]


def test_rollback_preserves_running_original(tmp_path, monkeypatch):
    old = row("companion-worker")
    monkeypatch.setattr(rolling, "inspect", lambda _: {"companion-worker": old})
    monkeypatch.setattr(rolling, "docker", lambda *_: pytest.fail("old worker was running"))
    step = {}
    rolling.restore("project", "companion-worker", old, tmp_path, tmp_path / "unused", {}, step)
    assert step == {"rollback": "ORIGINAL_RUNNING"}


@pytest.mark.parametrize("stop_attempted", [False, True])
def test_failure_receipt_distinguishes_preflight_from_unconfirmed_rollback(
    tmp_path, monkeypatch, stop_attempted,
):
    service = "companion-worker"
    old = row(service)
    plan_path, output = tmp_path / "plan.json", tmp_path / "release"
    plan_path.write_text("{}")
    monkeypatch.setattr(sys, "argv", ["rolling", "--plan", str(plan_path), "--core-image", NEW,
                                      "--state-directory", str(tmp_path), "--output", str(output)])
    monkeypatch.setattr(rolling, "inspect", lambda *_: {service: old})
    monkeypatch.setattr(rolling, "docker", lambda *_: SimpleNamespace(stdout=NEW))
    monkeypatch.setattr(rolling, "plan_services", lambda *_: [service])

    def roll(*args, expected):
        assert expected is old
        if stop_attempted:
            args[-1]["steps"].append({"service": service, "stop_started": "mock-start"})
        raise RuntimeError("mock failure")

    def restore(*args):
        assert stop_attempted
        raise RuntimeError("candidate lock still held")

    monkeypatch.setattr(rolling, "roll", roll)
    monkeypatch.setattr(rolling, "restore", restore)
    assert rolling.main() == 2
    receipt = json.loads((output / "receipt.json").read_text())
    assert receipt["stopped_at"] == service and len(receipt["steps"]) == 1
    step = receipt["steps"][0]
    assert step["result"] == "FAILED" and step["error"] == "mock failure"
    if stop_attempted:
        assert step["rollback"] == "STOP_RELEASE_REQUIRED" and "lock" in step["rollback_error"]
    else:
        assert "rollback" not in step


@pytest.mark.parametrize("steady_owner", [True, False])
def test_ready_requires_own_child_pid_for_each_lock_in_both_samples(
    tmp_path, monkeypatch, host_locks, steady_owner,
):
    service = "companion-life-worker"
    current = row(service, NEW, StartedAt="mock-start")
    current["Id"] = "replacement"
    samples = []

    def top(*args, **kwargs):
        assert args == ("top", "replacement", "-eo", "pid")
        samples.append(len(samples))
        return SimpleNamespace(returncode=0, stdout="PID\n 111\n 222")

    def holders(path, locks, *, exclusive):
        assert exclusive
        if path.name == "diary-worker.lock" and (
            len(samples) == 1 or len(samples) == 3 and not steady_owner
        ):
            return [999]
        return [222]

    monkeypatch.setattr(rolling, "docker", top)
    monkeypatch.setattr(rolling, "inspect", lambda _: {service: current})
    monkeypatch.setattr(rolling, "lock_holders", holders)
    monkeypatch.setattr(rolling.time, "sleep", lambda _: None)
    if steady_owner:
        assert rolling.wait_started("project", service, NEW, tmp_path, row(service)) is current
    else:
        with pytest.raises(RuntimeError, match="did not stay up"):
            rolling.wait_started("project", service, NEW, tmp_path, row(service))
    assert len(samples) == 3


def test_life_worker_waits_for_both_of_its_locks(tmp_path):
    from companion.worker_lock import single_worker

    paths = rolling.lock_paths(tmp_path, "companion-life-worker")
    assert [p.name for p in paths] == [
        "life-worker.lock", "diary-worker.lock"]
    with single_worker(tmp_path, "life-worker"), single_worker(tmp_path, "diary-worker"):
        assert all(path.is_file() for path in paths)


def test_ledger_reads_native_rows_through_the_api_configuration(core, tmp_path, monkeypatch):
    from tests.conftest import ingest
    from tests.postgres_fixture import logical_state

    ingest(core)
    core.store.insert("model_usage", usage_id="usage_rolling", request_id="request_rolling",
                      scenario="chat", provider="synthetic", model="synthetic", state="UNKNOWN",
                      occurred_at=core.clock())
    before = logical_state(core.store)
    env = {name: value for name, value in os.environ.items() if not name.startswith("COMPANION_")}
    env.update(COMPANION_CONFIG=str(tmp_path / "absent.toml"),
               COMPANION_DATABASE=core.settings.database.get_secret_value(),
               COMPANION_OWNER_QQ_ID=core.settings.owner_qq_id,
               COMPANION_BOT_QQ_ID=core.settings.bot_qq_id,
               COMPANION_BRIDGE_TOKEN="synthetic-rolling-ledger-token")

    def execute(*args, **kwargs):
        assert args[:3] == ("exec", "companion-api-id", "/app/.venv/bin/python")
        assert core.settings.database.get_secret_value() not in str(args)
        return subprocess.run([sys.executable, *args[3:]], env=env, capture_output=True,
                              text=True, check=True, timeout=kwargs["timeout"])

    monkeypatch.setattr(rolling, "docker", execute)
    assert rolling.ledger(row("companion-api")) == {
        "authority": None, "unknown": 1, "jobs": {"QUEUED": 1}, "deliveries": {}}
    assert logical_state(core.store) == before


@pytest.mark.parametrize("exit_code,held", [(0, False), (1, False), (0, True)])
def test_cost_unknown_warning_preserves_clean_stop_and_lock_requirements(
    tmp_path, monkeypatch, exit_code, held,
):
    current = rows()
    before = {"authority": [1, "ACTIVE"], "unknown": 0, "jobs": {}, "deliveries": {}}
    after = {**before, "unknown": 1}
    snapshots = iter((before, after))
    monkeypatch.setattr(rolling, "inspect", lambda project: current)
    monkeypatch.setattr(rolling, "ledger", lambda api: next(snapshots))
    monkeypatch.setattr(rolling, "lock_holders", lambda path, locks: [42] if held else [])
    original_read = Path.read_text

    def read(path, *args, **kwargs):
        return "" if path == Path('/proc/locks') else original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    commands = []

    def docker(*args, **kwargs):
        commands.append(args)
        stopped = {"Running": False, "ExitCode": exit_code, "FinishedAt": "synthetic-stop"}
        return SimpleNamespace(stdout=json.dumps([{"State": stopped}]) if args[0] == "inspect"
                               else "")

    monkeypatch.setattr(rolling, "docker", docker)
    replacement = row("companion-worker", NEW, StartedAt="synthetic-start")
    replacement["Id"] = "synthetic-new-worker"
    monkeypatch.setattr(rolling, "wait_started", lambda *args: replacement)
    receipt, images = {"steps": []}, {}

    def run():
        rolling.roll("synthetic-project", "companion-worker", NEW, tmp_path,
                     tmp_path / "override.json", images, receipt)

    if exit_code or held:
        with pytest.raises(RuntimeError, match="stop cleanly|worker lock"):
            run()
        assert images == {} and not any("up" in command for command in commands)
    else:
        run()
        assert receipt["steps"][0]["warnings"] == ["MODEL_COST_UNKNOWN_CHANGED"]
        assert receipt["steps"][0]["result"] == "ROLLED"
        assert images == {"companion-worker": NEW}


@pytest.mark.skipif(sys.platform == "win32", reason="/proc/locks device numbers are Linux")
def test_lock_holders_match_the_exact_inode(tmp_path):
    path = tmp_path / "core.db.worker.lock"
    path.write_text("1")
    info = path.stat()
    device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}"
    text = (f"1: FLOCK  ADVISORY  WRITE 4242 {device}:{info.st_ino} 0 EOF\n"
            f"2: FLOCK  ADVISORY  WRITE 4343 {device}:{info.st_ino + 1} 0 EOF\n"
            f"3: POSIX  ADVISORY  WRITE 4444 {device}:{info.st_ino} 0 EOF\n")
    assert rolling.lock_holders(path, text) == [4242]


def edge_plan(**overrides):
    current = rows()
    value = {"class": "EDGE", "changes": {"bridge": {"from": "sha256:" + "c" * 64, "to": NEW,
                                                     "services": ["bridge"]}},
             "services": {name: {"image": item["Image"]} for name, item in current.items()}}
    value.update(overrides)
    return value


def test_edge_release_replaces_only_planned_edge_services():
    from scripts import edge_release

    assert edge_release.plan_steps(edge_plan(), rows(), {"bridge": NEW}) == [
        ("bridge", "bridge")]
    with pytest.raises(ValueError, match="EDGE"):
        edge_release.plan_steps(edge_plan(**{"class": "R"}), rows(), {"bridge": NEW})
    with pytest.raises(ValueError, match="targets"):
        edge_release.plan_steps(edge_plan(), rows(), {"bridge": NEW, "ui": NEW})
    with pytest.raises(ValueError, match="different"):
        edge_release.plan_steps(edge_plan(), rows(), {"bridge": OLD})
    drifted = rows()
    drifted["bridge"]["Image"] = OLD
    with pytest.raises(ValueError, match="changed since"):
        edge_release.plan_steps(edge_plan(), drifted, {"bridge": NEW})


def test_edge_release_reads_only_json_events_from_logs(monkeypatch):
    from scripts import edge_release

    class Result:
        stdout = ('{"event": "owner_backfill", "added": 1}\nplain text\n'
                  '{"stage": "ws_connected"}\n{broken\n')
        stderr = ""

    monkeypatch.setattr(rolling, "docker", lambda *args, **kwargs: Result())
    assert edge_release.events("bridge-id", "owner_backfill") == [
        {"event": "owner_backfill", "added": 1}]
    assert edge_release.events("bridge-id", "ws_connected") == [{"stage": "ws_connected"}]


def test_a_worker_left_on_a_newer_image_by_an_earlier_roll_is_still_rolled():
    current = rows()
    middle = "sha256:" + "f" * 64
    current["companion-worker"]["Image"] = middle
    value = plan(services={name: {"image": item["Image"]} for name, item in current.items()})
    assert rolling.plan_services(value, current, NEW) == [
        "companion-content-worker", "companion-life-worker", "companion-worker"]
    current["companion-worker"]["Image"] = NEW
    value["services"]["companion-worker"]["image"] = NEW
    assert rolling.plan_services(value, current, NEW) == [
        "companion-content-worker", "companion-life-worker"]


def test_core_changes_include_workers_that_run_a_newer_image():
    current = {"companion-api": {"image": OLD}, "companion-worker": {"image": NEW},
               "bridge": {"image": "sha256:" + "c" * 64}}
    assert release_plan.changes(current, {"core": "sha256:" + "d" * 64})["core"][
        "services"] == ["companion-api", "companion-worker"]
