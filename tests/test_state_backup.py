"""MASTER section 14 slice: agent-voice backup / restore / health / migration.

Durable-state honesty (from this repo's own code):
  * the ONLY file the endpoint itself writes locally is
    ``<AGENT_VOICE_STATE>/seckey`` - a private key, so it is EXCLUDED from
    every archive by name (no private key, credential or relay secret ever
    enters a backup).
  * the invite-token replay ledger and live sessions are in-memory only;
    the CARD identity binding is published to Nostr (kind:0); card memory
    lives in the external memory service. None of those are local files,
    so none are in the archive - restore cannot (and does not pretend to)
    resurrect them.
  * what IS backed up: this deployment's operator config copies kept in
    the state dir - the allow-listed members in
    ``agent_voice.state_backup.ALLOWED_MEMBERS``.
"""
import hashlib
import json
import os
import secrets
import stat
import zipfile

import pytest

from agent_voice import state_backup as sb

COMPANY = "acme"


def _state(tmp_path, *, seckey=True, perms=0o600):
    d = tmp_path / "state"
    d.mkdir()
    if seckey:
        f = d / "seckey"
        f.write_text(secrets.token_hex(32))
        f.chmod(perms)
    (d / "pronunciation.json").write_text(
        json.dumps({"phrases": {"acai bowl": "[[x]] bowl"}}))
    (d / "card.json").write_text(json.dumps(
        {"id": "acme", "format": "business-card/0.2", "offerings": []}))
    (d / "notes.txt").write_text("operator scratch, not backed up")
    return d


def _backup(tmp_path, state=None, company=COMPANY):
    state = state or _state(tmp_path)
    archive = tmp_path / "backup.zip"
    manifest = sb.create_backup(state, archive, company=company)
    return state, archive, manifest


def _rewrite_zip(path, mutate):
    items = {}
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            items[name] = z.read(name)
    mutate(items)
    with zipfile.ZipFile(path, "w") as z:
        for name, data in items.items():
            z.writestr(name, data)


def test_round_trip_and_secrets_never_in_archive(tmp_path):
    state, archive, manifest = _backup(tmp_path)
    assert manifest["schema"] == sb.MANIFEST_SCHEMA
    assert manifest["schema_version"] == sb.SCHEMA_VERSION
    assert manifest["company"] == COMPANY
    assert set(manifest["members"]) == set(sb.ALLOWED_MEMBERS)
    for name, meta in manifest["members"].items():
        data = (state / name).read_bytes()
        assert meta["sha256"] == hashlib.sha256(data).hexdigest()
        assert meta["size"] == len(data)
    assert "seckey" in manifest["excluded"]
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        assert "seckey" not in names and "notes.txt" not in names
        blob = b"".join(z.read(n) for n in names)
    assert (state / "seckey").read_bytes() not in blob
    # restore into an empty target: byte-identical members, nothing else
    target = tmp_path / "restored"
    result = sb.restore_backup(archive, target, company=COMPANY)
    assert sorted(result["restored"]) == sorted(sb.ALLOWED_MEMBERS)
    for name in sb.ALLOWED_MEMBERS:
        assert (target / name).read_bytes() == (state / name).read_bytes()
    assert not (target / "seckey").exists()
    assert not (target / "notes.txt").exists()


def test_tampered_member_fails_by_name_and_writes_nothing(tmp_path):
    _state_path, archive, _m = _backup(tmp_path)
    def flip(items):
        data = bytearray(items["card.json"])
        data[0] ^= 0xFF
        items["card.json"] = bytes(data)
    _rewrite_zip(archive, flip)
    target = tmp_path / "out"
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(archive, target, company=COMPANY)
    assert ei.value.code == "hash_mismatch"
    assert not target.exists() or not any(target.iterdir())


def test_corrupt_archive_fails_by_name(tmp_path):
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"this is not a zip archive at all")
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(bad, tmp_path / "out", company=COMPANY)
    assert ei.value.code == "corrupt_archive"


def test_missing_member_fails_by_name(tmp_path):
    _s, archive, _m = _backup(tmp_path)
    _rewrite_zip(archive, lambda items: items.pop("pronunciation.json"))
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(archive, tmp_path / "out", company=COMPANY)
    assert ei.value.code == "missing_member"


def test_archive_with_secret_member_fails_by_name(tmp_path):
    _s, archive, _m = _backup(tmp_path)
    _rewrite_zip(archive, lambda items: items.__setitem__("seckey", b"00" * 32))
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(archive, tmp_path / "out", company=COMPANY)
    assert ei.value.code == "excluded_member"


def test_wrong_company_and_wrong_schema_fail_by_name(tmp_path):
    _s, archive, _m = _backup(tmp_path)
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(archive, tmp_path / "o1", company="other-co")
    assert ei.value.code == "wrong_company"
    def bump(items):
        man = json.loads(items["manifest.json"])
        man["schema_version"] = 99
        items["manifest.json"] = json.dumps(man).encode()
    _rewrite_zip(archive, bump)
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(archive, tmp_path / "o2", company=COMPANY)
    assert ei.value.code == "unsupported_schema_version"
    assert "migration" in str(ei.value)


def test_nonempty_target_refused_unrelated_untouched_overwrite_allowed_control(tmp_path):
    state, archive, _m = _backup(tmp_path)
    target = tmp_path / "live"
    target.mkdir()
    (target / "keep.txt").write_text("do not touch")
    (target / "card.json").write_text('{"id": "old"}')
    with pytest.raises(sb.BackupError) as ei:
        sb.restore_backup(archive, target, company=COMPANY)
    assert ei.value.code == "non_empty_target"
    assert (target / "keep.txt").read_text() == "do not touch"
    # explicit overwrite: allow-listed members replaced, unrelated untouched
    sb.restore_backup(archive, target, company=COMPANY, overwrite=True)
    assert (target / "keep.txt").read_text() == "do not touch"
    assert (target / "card.json").read_bytes() == (state / "card.json").read_bytes()


def test_backup_missing_state_dir_and_secret_globs_excluded(tmp_path):
    with pytest.raises(sb.BackupError) as ei:
        sb.create_backup(tmp_path / "nope", tmp_path / "b.zip", company=COMPANY)
    assert ei.value.code == "missing_state_dir"
    state = _state(tmp_path)
    (state / "relay-secret.key").write_text("nope")
    (state / "api_credential.json").write_text("{}")
    _s, archive, manifest = _backup(tmp_path / "sub", state)
    assert "relay-secret.key" in manifest["excluded"]
    assert "api_credential.json" in manifest["excluded"]
    with zipfile.ZipFile(archive) as z:
        assert not any(n.endswith(".key") or "credential" in n for n in z.namelist())


def test_health_ok_skip_and_fail_shapes(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_VOICE_SECKEY", raising=False)
    state = _state(tmp_path)
    status, lines = sb.health(state)
    assert status == "ok", lines
    # env-managed key: the file check is a CLAIMED skip, never a pass
    monkeypatch.setenv("AGENT_VOICE_SECKEY", secrets.token_hex(32))
    status, lines = sb.health(state)
    assert status == "skip"
    assert any("seckey" in l and "skip" in l for l in lines)
    monkeypatch.delenv("AGENT_VOICE_SECKEY")
    # corrupt key -> fail by name
    (state / "seckey").write_text("not-hex")
    status, lines = sb.health(state)
    assert status == "fail" and any("seckey_invalid" in l for l in lines)
    # world-readable key -> fail by name (never prints the key)
    (state / "seckey").write_text(secrets.token_hex(32))
    (state / "seckey").chmod(0o644)
    status, lines = sb.health(state)
    assert status == "fail" and any("seckey_perms_too_open" in l for l in lines)
    # unparseable allow-listed member -> fail by name
    (state / "seckey").chmod(0o600)
    (state / "pronunciation.json").write_text("{broken")
    status, lines = sb.health(state)
    assert status == "fail"
    assert any("member_unparseable:pronunciation.json" in l for l in lines)
    # missing dir -> fail, not skip
    status, _lines = sb.health(tmp_path / "ghost")
    assert status == "fail"


def test_previous_head_state_file_still_loads(tmp_path, monkeypatch):
    """Migration: a seckey file in the c9cbfd3 on-disk format (bare 64-hex,
    0600 - byte-for-byte what that code wrote) loads under current code."""
    pytest.importorskip("agent_phone")
    monkeypatch.delenv("AGENT_VOICE_SECKEY", raising=False)
    from agent_voice.__main__ import _load_or_create_seckey
    state = tmp_path / "state"
    state.mkdir()
    stored = secrets.token_hex(32)
    f = state / "seckey"
    f.write_text(stored)
    f.chmod(0o600)
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    loaded = _load_or_create_seckey(state)
    assert loaded.hex() == stored
    assert f.read_text() == stored  # untouched, not rotated/invented
