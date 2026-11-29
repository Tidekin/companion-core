"""EDGE release for a class EDGE plan: replace UI, Reader and Bridge one at a time, no STOP.

Run on the deployment host as the Docker operator, after `scripts/release_plan.py`
reported class EDGE for the same target images. Core API and workers are not touched.
Services go in a fixed order, UI first and Bridge last, because the Bridge carries the
owner custody and the others hold no ledger. For each service it:

1. (Bridge) rereads the Spool read-only: custody ACTIVE, no STOP marker, no send that
   started I/O without a platform result;
2. stops the old container with a grace period longer than the service's own drain, and
   requires a clean exit; the Bridge must exit 0 (3 means its shutdown report found an
   unsettled send), release `instance.lock` and still show no unsettled send;
3. starts the service from its original Compose files plus an image-only override, waits
   until it runs (healthy when it has a healthcheck; the Bridge holds `instance.lock` and
   logs `ws_connected`), then 20 s without a restart and with the same configuration.

A failure puts the old image back for that service and stops; nothing that the new
process recorded is rolled back. An old Bridge that cannot read records written by the
new one fails closed at start, so a failed rollback is reported as STOP_RELEASE_REQUIRED.
The receipt records images, code revisions, config hashes, pause intervals, the Bridge
shutdown report, backfill coverage and held-input counts. Standard library only.
"""

import argparse
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

try:
    from scripts import release_plan
    from scripts import rolling_worker_release as rolling
except ImportError:  # Run as `python3 scripts/edge_release.py`.
    import release_plan
    import rolling_worker_release as rolling

ORDER = ("ui", "reader", "bridge")
GRACE_SECONDS = {"bridge": 90, "reader": 30, "ui": 15}
START_SECONDS = 120
STEADY_SECONDS = 20


def now():
    return datetime.now(UTC).isoformat()


def plan_steps(plan, rows, targets):
    """(group, service) pairs this plan may replace, after checking it still matches."""
    if plan.get("class") != "EDGE":
        raise ValueError("A class EDGE plan from release_plan.py is required")
    changes = plan.get("changes", {})
    if set(changes) != set(targets) or "core" in changes:
        raise ValueError("The targets differ from the plan")
    for group, change in changes.items():
        if change["to"] != targets[group]:
            raise ValueError(f"The plan was made for a different {group} image")
    for name, saved in plan["services"].items():
        if name not in rows or rows[name]["Image"] != saved["image"]:
            raise ValueError(f"{name} changed since the plan was made")
    return [(group, service) for group in ORDER if group in changes
            for service in changes[group]["services"]
            if rows[service]["Image"] == changes[group]["from"]]


def data_dir(row):
    """Host directory of the Bridge Spool (its lock and database sit there)."""
    for mount in row.get("Mounts", []):
        if mount["Type"] == "bind" and mount.get("RW") and Path(
                mount["Source"], "spool.sqlite3").is_file():
            return Path(mount["Source"])
    raise RuntimeError("Bridge Spool directory not found on this host")


def custody(row):
    return release_plan.bridge_custody({"mounts": [
        {"type": m["Type"], "source": m.get("Source"), "rw": bool(m.get("RW"))}
        for m in row.get("Mounts", [])]})


def lock_held(directory):
    return bool(rolling.lock_holders(directory / "instance.lock",
                                     Path("/proc/locks").read_text()))


def events(container, kind, since=None):
    """JSON log lines `{"event": kind, ...}` of a container; the Bridge never logs text."""
    args = ["logs", "--tail", "400", *(["--since", since] if since else []), container]
    result = rolling.docker(*args, check=False)
    found = []
    for line in (result.stdout + result.stderr).splitlines():
        if line.startswith("{"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if value.get("event") == kind or value.get("stage") == kind:
                found.append(value)
    return found


def version(row):
    """The image is the running code; Compose labels describe the deployment and are not
    rewritten by an image-only override, so they are kept apart from the image's own."""
    image = json.loads(rolling.docker("image", "inspect", row["Image"]).stdout)[0]
    own = image["Config"].get("Labels") or {}
    labels = row["Config"].get("Labels") or {}
    return {"image": row["Image"],
            "image_revision": {k: own[k] for k in release_plan.REVISION_LABELS if k in own},
            "deployment_revision": {k: labels[k] for k in release_plan.REVISION_LABELS
                                    if k in labels}}


def check_ready(group, row, directory):
    state = row["State"]
    if not state["Running"]:
        return False
    if "Health" in state and state["Health"]["Status"] != "healthy":
        return False
    if group == "bridge":
        processes = rolling.docker("top", row["Id"], "-eo", "pid", check=False, timeout=10)
        if processes.returncode:
            return False
        pids = {int(pid) for pid in processes.stdout.split() if pid.isdigit()}
        try:
            holders = rolling.lock_holders(directory / "instance.lock",
                                           Path("/proc/locks").read_text(), exclusive=True)
        except FileNotFoundError:
            return False
        active = custody(row)
        return (bool(pids.intersection(holders)) and active.get("state") == "ACTIVE"
                and not active.get("stop_requested")
                and bool(events(row["Id"], "ws_connected", state["StartedAt"])))
    return True


def wait_ready(project, group, service, image, old, directory):
    deadline = time.monotonic() + START_SECONDS
    while time.monotonic() < deadline:
        row = rolling.inspect(project).get(service)
        if (row and row["Image"] == image and row["Id"] != old["Id"]
                and check_ready(group, row, directory)):
            break
        time.sleep(1)
    else:
        # Bridge logs carry codes and counts, never message text.
        current = rolling.inspect(project).get(service)
        tail = []
        if current and current["Id"] != old["Id"]:
            tail = [line for line in rolling.docker("logs", "--tail", "5", current["Id"],
                                                    check=False).stdout.splitlines()
                    if line.startswith("{")]
        raise RuntimeError(f"{service} did not become ready in {START_SECONDS}s: "
                           + " ".join(tail)[-200:])
    ready = now()
    first = row
    time.sleep(STEADY_SECONDS)
    row = rolling.inspect(project).get(service)
    if (not row or row["Id"] != first["Id"] or row["Image"] != image or row["RestartCount"]
            or row["State"]["StartedAt"] != first["State"]["StartedAt"]
            or not check_ready(group, row, directory)):
        raise RuntimeError(f"{service} did not stay ready")
    if rolling.effective(row) != rolling.effective(old):
        raise RuntimeError(f"{service} configuration changed beyond the image")
    return row, ready


def stop(group, service, old, directory, step):
    if group == "bridge":
        before = custody(old)
        step["custody_before"] = before
        if before.get("state") != "ACTIVE" or before.get("stop_requested"):
            raise RuntimeError("Bridge custody is not ACTIVE; use the STOP procedure")
        if before.get("unsettled_sends"):
            raise RuntimeError("Bridge has an unsettled send; reconcile it first")
    grace = GRACE_SECONDS[group]
    step["stop_started"] = now()
    rolling.docker("stop", "--time", str(grace), old["Id"], timeout=grace + 60)
    stopped = json.loads(rolling.docker("inspect", old["Id"]).stdout)[0]["State"]
    step.update(stopped_at=stopped["FinishedAt"], exit_code=stopped["ExitCode"])
    if stopped["Running"]:
        raise RuntimeError(f"{service} is still running")
    if group == "bridge":
        reports = events(old["Id"], "bridge_shutdown_report")
        step["shutdown_report"] = reports[-1] if reports else None
        after = custody(old)
        step["custody_after_stop"] = after
        if stopped["ExitCode"] != 0:
            raise RuntimeError(f"Bridge did not stop cleanly (exit {stopped['ExitCode']})")
        if lock_held(directory):
            raise RuntimeError("Bridge still holds instance.lock after stopping")
        if (after.get("unsettled_sends") or after.get("state") != "ACTIVE"
                or after.get("stop_requested")):
            raise RuntimeError("Bridge stop left an unsettled send or a stopped custody")
    step["stop_verified"] = True


def replace(project, group, service, image, override, images, step, old):
    directory = data_dir(old) if group == "bridge" else None
    step.update(old_container=old["Id"], old=version(old))
    if rolling.inspect(project)[service]["Id"] != old["Id"]:
        raise RuntimeError(f"{service} changed since the plan was checked")
    stop(group, service, old, directory, step)
    images[service] = image
    rolling.write_override(override, images)
    started = now()
    rolling.docker(*rolling.compose(old, override), "up", "-d", "--no-deps", "--no-build",
                   "--pull", "never", "--force-recreate", service, timeout=300)
    new, ready = wait_ready(project, group, service, image, old, directory)
    step.update(new_container=new["Id"], new=version(new), started=new["State"]["StartedAt"],
                ready_at=ready, result="REPLACED")
    if group == "bridge":
        step["custody_after_start"] = custody(new)
        backfill = events(new["Id"], "owner_backfill", started)
        step["backfill"] = backfill[-1] if backfill else None
        step["held_inputs"] = events(new["Id"], "owner_input_hold", started)


def restore(project, group, service, row, override, images, evidence):
    """Drain a running candidate, then verify the pinned original image."""
    directory = data_dir(row) if group == "bridge" else None
    current = rolling.inspect(project).get(service)
    if current and current["State"]["Running"]:
        if current["Id"] == row["Id"] or current["Image"] != images.get(service):
            raise RuntimeError(f"Unexpected running {service} before rollback")
        stop(group, service, current, directory, evidence)
    elif group == "bridge":
        # A failed Compose command can leave either an exited candidate or no container.
        after = custody(row)
        evidence["custody_before_restore"] = after
        if ((current and current["State"]["ExitCode"]) or lock_held(directory)
                or after.get("unsettled_sends")
                or after.get("state") != "ACTIVE" or after.get("stop_requested")):
            raise RuntimeError("Bridge requires custody reconciliation before rollback")
    images[service] = row["Image"]
    rolling.write_override(override, images)
    evidence["pinned_image"] = row["Image"]
    rolling.docker(*rolling.compose(row, override), "up", "-d", "--no-deps", "--no-build",
                   "--pull", "never", "--force-recreate", service, timeout=300)
    restored, ready = wait_ready(project, group, service, row["Image"], row, directory)
    evidence.update(container=restored["Id"], image=restored["Image"], ready_at=ready,
                    started=restored["State"]["StartedAt"], verified_at=now())


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", default="companion-main")
    parser.add_argument("--plan", type=Path, required=True, help="plan.json of class EDGE")
    parser.add_argument("--target", action="append", default=[], metavar="COMPONENT=IMAGE")
    parser.add_argument("--output", type=Path, required=True,
                        help="New directory kept for the override file and the receipt")
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    targets = {group: release_plan.image_id(image) for group, image in
               (item.split("=", 1) for item in args.target)}
    rows = rolling.inspect(args.project)
    steps = plan_steps(plan, rows, targets)
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    override = args.output / "compose.edge.json"
    images = {}
    receipt = {"schema_version": 1, "project": args.project, "targets": targets,
               "started": now(), "steps": [], "override": str(override),
               "delivery_evidence": "PLATFORM_ACK_ONLY"}
    status = 0
    for group, service in steps:
        step = {"group": group, "service": service}
        receipt["steps"].append(step)
        try:
            replace(args.project, group, service, targets[group], override, images, step,
                    rows[service])
        except Exception as error:  # noqa: BLE001 - report, put the old image back, stop
            step.update(result="FAILED", error=str(error)[:300])
            if step.get("stop_verified"):
                evidence = step["rollback_evidence"] = {}
                try:
                    restore(args.project, group, service, rows[service], override, images, evidence)
                    step["rollback"] = "OLD_IMAGE_RUNNING"
                except Exception as rollback_error:  # noqa: BLE001 - preserve both failures
                    step.update(rollback="STOP_RELEASE_REQUIRED",
                                rollback_error=str(rollback_error)[:300])
            elif "stop_started" in step:
                step["rollback"] = "STOP_RELEASE_REQUIRED"
            receipt["stopped_at"] = service
            status = 2
            break
    receipt["finished"] = now()
    (args.output / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n",
                                              encoding="utf-8")
    print(json.dumps(receipt, indent=2))
    return status


if __name__ == "__main__":
    sys.exit(main())
