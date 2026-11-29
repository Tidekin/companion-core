"""Replay and admission against a single campaign ledger shared by native persona processes."""

import json
import os
import subprocess
import sys

import pytest


def meter(path):
    from scripts.memory_benchmark.budget import Budget

    return Budget(path, base_url="https://offline.invalid",
                  pricing=dict(input_rate=1, cached_input_rate=1, output_rate=1, safety_factor=1),
                  total_cny=2, inference_cny=1)


def test_reserve_folds_only_new_rows_and_holds_another_process_unknown(
        tmp_path, campaign_runner, monkeypatch):
    path = tmp_path / "shared.jsonl"
    budget = meter(path)
    payload = {"messages": [], "max_tokens": 1}
    for _ in range(30):
        request, maximum = budget.reserve(payload, "inference")
        budget.settle(request, maximum, {"usage": {"prompt_tokens": 10, "completion_tokens": 4}})
    used, rows = budget.snapshot()
    rows[request]["usage"]["prompt_tokens"] = 999
    assert budget.snapshot()[1][request]["usage"]["prompt_tokens"] == 10
    subtotal = 30 * 14 / 1_000_000
    assert used == pytest.approx(subtotal)

    subprocess.run([sys.executable, "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
from scripts.memory_benchmark.budget import Budget
b = Budget(sys.argv[2], base_url='offline', pricing={}, total_cny=2, inference_cny=1)
b.append(dict(id='other', state='RESERVED', phase='inference:other', charged_or_held_cny=.999))
b.unknown('other', .999, 'transport')
""", str(campaign_runner), str(path)], check=True, timeout=30)
    decoded = []
    original = json.loads
    def loads(value, *args, **kwargs):
        decoded.append(value)
        return original(value, *args, **kwargs)
    monkeypatch.setattr(json, "loads", loads)
    with pytest.raises(RuntimeError, match="CNY_CAP"):
        budget.reserve(payload, "inference")
    assert len(decoded) == 2  # Only the appended reservation and its transition.
    used, rows = budget.snapshot()
    assert used == pytest.approx(subtotal + .999)
    assert rows["other"]["state"] == "UNKNOWN" and rows["other"]["phase"] == "inference:other"
    judge_request, _ = budget.reserve(payload, "judge")
    assert budget.snapshot()[1][judge_request]["state"] == "RESERVED"


@pytest.mark.parametrize("change", [
    "replace", "shrink", "truncate_and_grow", "same_size", "same_size_then_local_append"])
def test_changed_file_rebuilds_balances_before_admission(
        tmp_path, campaign_runner, monkeypatch, change):
    path = tmp_path / "ledger.jsonl"
    budget = meter(path)
    budget.append({"id": "a", "state": "SETTLED", "charged_or_held_cny": 0.1})
    budget.append({"id": "b", "state": "UNKNOWN", "charged_or_held_cny": 0.2})
    previous = path.stat()
    if change.startswith("same_size"):
        # Some filesystems also report identical change times for rapid writes.
        # Keep the real bytes, sizes, identities and modification times in the test.
        fstat = os.fstat
        def same_change_time(fd):
            info = fstat(fd)
            if os.path.samestat(info, previous):
                return os.stat_result(info, {
                    "st_ctime_ns": previous.st_ctime_ns, "st_mtime_ns": info.st_mtime_ns,
                    "st_atime_ns": info.st_atime_ns})
            return info
        monkeypatch.setattr(os, "fstat", same_change_time)
    assert budget.snapshot()[0] == pytest.approx(.3)
    raw = path.read_bytes()
    replacement = raw.replace(b"0.1", b"1.1")
    if change == "shrink":
        replacement = replacement.splitlines(keepends=True)[0]
    elif change == "truncate_and_grow":
        replacement += b'{"id":"b","state":"settled","charged_or_held_cny":0.2}\n'
    if change == "replace":
        other = path.with_suffix(".new")
        other.write_bytes(replacement)
        other.replace(path)
    else:
        path.write_bytes(replacement)
    if change.startswith("same_size"):
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        current = path.stat()
        assert (current.st_ino, current.st_size, current.st_mtime_ns) == (
            previous.st_ino, previous.st_size, previous.st_mtime_ns)
    if change == "same_size_then_local_append":
        budget.unknown("b", .2, "no provider response")
        assert budget.snapshot() == meter(path).snapshot()
    with pytest.raises(RuntimeError, match="CNY_CAP"):
        budget.reserve({"max_tokens": 1}, "inference")
    assert budget.snapshot() == meter(path).snapshot()


def test_torn_tail_fails_closed_and_corrected_ledger_can_resume(tmp_path, campaign_runner):
    path = tmp_path / "ledger.jsonl"
    budget = meter(path)
    request, maximum = budget.reserve({"max_tokens": 1}, "inference")
    original = path.read_bytes()
    budget.snapshot()
    with path.open("ab") as out:
        out.write(b'{"id":')
    with pytest.raises(ValueError):
        budget.reserve({"max_tokens": 1}, "inference")
    path.write_bytes(original.rstrip(b"\r\n"))  # Historical final record has no newline.
    budget.unknown(request, maximum, "interrupted")
    assert budget.snapshot() == meter(path).snapshot()
    assert budget.snapshot()[1][request]["state"] == "UNKNOWN"


def test_partial_id_is_folded_before_requiring_charge(tmp_path, campaign_runner):
    budget = meter(tmp_path / "ledger.jsonl")
    budget.append({"id": "legacy", "phase": "inference"})
    with pytest.raises(ValueError, match="Missing charged"):
        budget.reserve({"max_tokens": 1}, "judge")
    budget.unknown("legacy", .4, "offline")
    total, rows = budget.snapshot()
    assert total == .4 and rows["legacy"]["phase"] == "inference"
    assert rows["legacy"]["state"] == "UNKNOWN"
