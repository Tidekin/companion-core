"""Prove the prepared native snapshot is the source frozen before the bank."""

import hashlib
import importlib
import json
import subprocess
import sys

import pytest


@pytest.fixture
def source_round(tmp_path, monkeypatch, campaign_runner):
    monkeypatch.syspath_prepend(str(campaign_runner.parent))
    monkeypatch.delitem(sys.modules, "prepare", raising=False)
    monkeypatch.delitem(sys.modules, "roundcfg", raising=False)
    prepare = importlib.import_module("prepare")
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=test",
                                        "-c", "user.email=test@invalid", *args],
                                       encoding="utf8").strip()

    git("init", "-q", "-b", "main")
    (repo / "companion").mkdir()
    (repo / "tests").mkdir()
    (repo / "tests/__init__.py").touch()
    (repo / "companion/file_parser.py").write_bytes(b"# test parser\n")
    (repo / "generation").write_bytes(b"A")
    git("add", ".")
    git("commit", "-qm", "A")
    frozen_commit = git("rev-parse", "HEAD")
    key_file = tmp_path / "offline.env"
    key_file.write_text("COMPANION_MODEL_KEY=offline-test-value", "utf8")
    db_file = tmp_path / "db.json"
    prepare.save(db_file, {"P1": "dbname=offline"})
    prepare.save(tmp_path / "round.json", dict(
        arms={"old": "HEAD", "new": "main"}, source_checkout=str(repo),
        workspace=str(tmp_path), embedding_cache_dir=str(tmp_path / "cache"),
        postgres={"connections_file": str(db_file)}, credentials={"env_file": str(key_file)},
        parser={"transport": "docker", "source_sha256": hashlib.sha256(
            b"# test parser\n").hexdigest()}))
    r = prepare.Round(tmp_path)
    (r.suite / "inputs").mkdir(parents=True)
    (r.suite / "review-only").mkdir()
    (r.suite / "questions.jsonl").write_text(json.dumps(dict(
        kind="semantic_memory", id="Q", persona="P1", now="2026-08-01T12:00:00+00:00")), "utf8")
    (r.suite / "inputs/P1.jsonl").write_text('{"now":"2026-08-01T09:00:00+00:00"}', "utf8")
    (r.suite / "review-only/criteria.jsonl").write_text('{"id":"Q"}', "utf8")

    def bank(source_sha):
        prepare.save(r.suite / "manifest.json", {"source_freeze_sha256": source_sha})
        prepare.save(r.bank / "bundle-manifest.json", {
            "semantic": 1, "files_sha256": {p.relative_to(r.bank).as_posix(): prepare.sha(p)
                                            for p in r.suite.rglob("*") if p.is_file()}})
        prepare.save(r.root / "corpus-freeze.json", {
            "bundle_manifest_sha256": prepare.sha(r.bank / "bundle-manifest.json"),
            "questions_sha256": prepare.sha(r.suite / "questions.jsonl"),
            "criteria_sha256": prepare.sha(r.suite / "review-only/criteria.jsonl")})

    def advance():
        (repo / "generation").write_bytes(b"B")
        git("commit", "-qam", "B")
        assert git("rev-parse", "HEAD") != frozen_commit

    yield prepare, r, frozen_commit, bank, advance
    for name in ("prepare", "roundcfg"):
        sys.modules.pop(name, None)


@pytest.mark.parametrize("bank_first", [False, True])
def test_prepare_archives_frozen_git_commit_after_branch_moves(
        source_round, monkeypatch, bank_first):
    prepare, r, commit, bank, advance = source_round
    source = r.root / "source-freeze.json"
    if bank_first:
        bank(None)
    prepare.source(r)
    if not bank_first:
        bank(prepare.sha(source))
    advance()
    probes = []
    monkeypatch.setattr(prepare, "parser_probe", lambda cfg: probes.append(cfg["source_commit"]))
    prepare.arms(r)
    assert probes == [commit]
    for arm in r.cfg["arms"]:
        run = r.arm_dir(arm)
        assert prepare.validate_run(run)["source_commit"] == commit
        assert (run / "source/generation").read_bytes() == b"A"
    receipt = json.loads((r.root / "campaign-freeze.json").read_text())
    assert receipt["source_freeze_sha256"] == prepare.sha(source)
    assert not r.deepseek_ledger.exists()


@pytest.mark.parametrize("changed", ["round", "defaults", "source", "manifest", "corpus"])
def test_prepare_refuses_divergent_receipts_before_probe(source_round, monkeypatch, changed):
    prepare, r, _, bank, _ = source_round
    source = r.root / "source-freeze.json"
    prepare.source(r)
    bank(prepare.sha(source))
    if changed == "round":
        path = r.root / "round.json"
    elif changed == "corpus":
        path = r.bank / "bundle-manifest.json"
    elif changed == "manifest":
        path = r.suite / "manifest.json"
    elif changed == "source":
        path = source
    else:
        monkeypatch.setitem(r.cfg["native"], "max_output_tokens", 999)
        path = None
    if path:
        path.write_bytes(path.read_bytes() + b"\n")
    monkeypatch.setattr(prepare, "parser_probe", lambda _: pytest.fail("Unexpected parser call"))
    with pytest.raises(ValueError, match="freeze|frozen"):
        prepare.arms(r)
    assert not (r.root / "execution-freeze.json").exists()
    assert not (r.root / "new.toml").exists()
