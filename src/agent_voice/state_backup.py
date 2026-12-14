"""Backup / restore / health for agent-voice's own durable local state.

What is durable here, honestly (from this repo's code):
  * ``<state-dir>/seckey`` - the endpoint identity private key. It is the
    ONLY file the endpoint writes locally, and it is EXCLUDED from every
    archive by name: no private key, credential or relay secret ever goes
    into a backup. Back it up by copying the state dir yourself, 0600.
  * Operator config copies kept in the state dir - the allow-list under
    ALLOWED_MEMBERS (pronunciation.json, card.json). These are the only
    archive members.
  * Deliberately NOT local files, so never in an archive: the invite
    replay ledger and live sessions (in-memory only), the CARD identity
    binding (published to Nostr kind:0), card memory (external memory
    service), SDP/audio (ephemeral media). Restore does not resurrect
    them; a restored deployment re-publishes its binding and starts with
    an empty replay ledger, exactly like a fresh start.

Archive: a zip with ``manifest.json`` (schema, schema_version, company,
unix created_at, per-member sha256+size, excluded names) plus the member
files. Restore verifies manifest + every hash BEFORE writing anything
and refuses by named code (BackupError.code).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import zipfile
from pathlib import Path

MANIFEST_SCHEMA = "helix.agent-voice-backup/1"
SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"

#: The only relative names (inside the state dir) an archive may contain.
ALLOWED_MEMBERS = ("pronunciation.json", "card.json")

#: Names/patterns that must never enter an archive, even if asked.
EXCLUDED_NAMES = ("seckey",)
_EXCLUDED_SUFFIXES = (".key", ".pem")
_EXCLUDED_SUBSTRINGS = ("secret", "credential", "seckey")


class BackupError(Exception):
    """A named backup/restore refusal. ``code`` is the stable machine code."""

    def __init__(self, code: str, detail: str = ""):
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


def _is_excluded(name: str) -> bool:
    low = name.lower()
    return (name in EXCLUDED_NAMES
            or low.endswith(_EXCLUDED_SUFFIXES)
            or any(s in low for s in _EXCLUDED_SUBSTRINGS))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def classify_state_dir(state_dir: Path) -> tuple[list[str], list[str]]:
    """Split state-dir entries into (allow-listed members present, excluded)."""
    members, excluded = [], []
    if not state_dir.is_dir():
        return members, excluded
    for entry in sorted(state_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_file():
            continue
        if _is_excluded(entry.name):
            excluded.append(entry.name)
        elif entry.name in ALLOWED_MEMBERS:
            members.append(entry.name)
    return members, excluded


def create_backup(state_dir: Path, archive_path: Path, *, company: str) -> dict:
    """Write an allow-listed zip archive + manifest; return the manifest.

    Refuses (BackupError) on a missing state dir or an empty company.
    Excluded files (seckey, secrets) are named in the manifest's
    ``excluded`` list; their bytes are never read into the archive.
    """
    state_dir = Path(state_dir)
    if not state_dir.is_dir():
        raise BackupError("missing_state_dir", f"no state directory at {state_dir}")
    if not company or not company.strip():
        raise BackupError("missing_company", "a company/tenant name is required")
    members, excluded = classify_state_dir(state_dir)
    manifest = {
        "schema": MANIFEST_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "company": company,
        "created_at": int(time.time()),
        "excluded": excluded,
        "members": {},
    }
    payloads = {}
    for name in members:
        data = (state_dir / name).read_bytes()
        payloads[name] = data
        manifest["members"][name] = {"sha256": _sha256(data), "size": len(data)}
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = archive_path.with_suffix(archive_path.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr(MANIFEST_NAME, json.dumps(manifest, indent=1, sort_keys=True))
        for name, data in payloads.items():
            z.writestr(name, data)
    tmp.replace(archive_path)
    return manifest


def _load_verified(archive_path: Path, company: str) -> dict[str, bytes]:
    """Read + fully verify an archive. Returns {member: bytes}.

    Every refusal is raised BEFORE the caller writes anything.
    """
    try:
        zf = zipfile.ZipFile(archive_path)
    except (zipfile.BadZipFile, OSError) as e:
        raise BackupError("corrupt_archive", f"{archive_path}: {e}") from e
    with zf:
        names = zf.namelist()
        if MANIFEST_NAME not in names:
            raise BackupError("missing_manifest", "archive has no manifest.json")
        try:
            manifest = json.loads(zf.read(MANIFEST_NAME))
        except (ValueError, KeyError) as e:
            raise BackupError("corrupt_archive", f"unreadable manifest: {e}") from e
        if manifest.get("schema") != MANIFEST_SCHEMA:
            raise BackupError("unsupported_schema",
                              f"schema={manifest.get('schema')!r}, want {MANIFEST_SCHEMA!r}")
        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise BackupError(
                "unsupported_schema_version",
                f"schema_version={manifest.get('schema_version')!r}; no migration "
                f"from that version to v{SCHEMA_VERSION} is implemented")
        if manifest.get("company") != company:
            raise BackupError(
                "wrong_company",
                f"archive is for {manifest.get('company')!r}, not {company!r}")
        declared = manifest.get("members") or {}
        for name in declared:
            if _is_excluded(name) or name not in ALLOWED_MEMBERS:
                raise BackupError("excluded_member",
                                  f"manifest member {name!r} is not allow-listed")
        for name in names:
            if name != MANIFEST_NAME and name not in declared:
                raise BackupError("excluded_member",
                                  f"archive member {name!r} is not in the manifest allow-list")
        payloads: dict[str, bytes] = {}
        for name, meta in declared.items():
            if name not in names:
                raise BackupError("missing_member", f"manifest member {name!r} absent from archive")
            try:
                data = zf.read(name)
            except (zipfile.BadZipFile, OSError, RuntimeError) as e:
                raise BackupError("corrupt_archive", f"member {name!r}: {e}") from e
            if len(data) != meta.get("size"):
                raise BackupError("hash_mismatch", f"{name}: size {len(data)} != {meta.get('size')}")
            if _sha256(data) != meta.get("sha256"):
                raise BackupError("hash_mismatch", f"{name}: sha256 mismatch (tampered or corrupt)")
            payloads[name] = data
    return payloads


def restore_backup(archive_path: Path, target_dir: Path, *, company: str,
                   overwrite: bool = False) -> dict:
    """Verify, then write allow-listed members into target_dir.

    Refuses before writing on any verification failure, and refuses a
    non-empty target unless overwrite=True (then only allow-listed
    members are replaced; unrelated files untouched).
    """
    payloads = _load_verified(Path(archive_path), company)
    target = Path(target_dir)
    if target.exists() and any(target.iterdir()) and not overwrite:
        raise BackupError("non_empty_target",
                          f"{target} is not empty; pass overwrite to replace allow-listed members only")
    target.mkdir(parents=True, exist_ok=True)
    restored = []
    for name, data in payloads.items():
        dest = target / name
        tmp = dest.with_suffix(dest.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(dest)
        restored.append(name)
    return {"restored": sorted(restored)}


def health(state_dir: Path, *, company: str | None = None) -> tuple[str, list[str]]:
    """ok / fail / skip health for the local state dir.

    ``skip`` is never a pass: an env-managed seckey or an absent optional
    member makes the overall status skip, not ok. Lines name each check;
    the private key's value is never printed.
    """
    lines: list[str] = []
    state_dir = Path(state_dir)
    if not state_dir.is_dir():
        return "fail", [f"fail state_dir_missing: {state_dir}"]
    lines.append(f"ok state_dir: {state_dir}")
    failed = False
    skipped = False
    # identity key: present, valid hex, 32 bytes, owner-only perms
    if os.environ.get("AGENT_VOICE_SECKEY", "").strip():
        lines.append("skip seckey_env_managed: AGENT_VOICE_SECKEY is set, file check skipped")
        skipped = True
    else:
        keyfile = state_dir / "seckey"
        if not keyfile.is_file():
            lines.append("fail seckey_invalid: no seckey file and AGENT_VOICE_SECKEY unset")
            failed = True
        else:
            try:
                raw = bytes.fromhex(keyfile.read_text().strip())
                ok_key = len(raw) == 32
            except ValueError:
                ok_key = False
            if not ok_key:
                lines.append("fail seckey_invalid: seckey is not 32-byte hex")
                failed = True
            elif keyfile.stat().st_mode & 0o077:
                lines.append("fail seckey_perms_too_open: seckey must be 0600")
                failed = True
            else:
                lines.append("ok seckey: 32-byte hex, 0600")
    # allow-listed members, when present, must parse as JSON objects
    for name in ALLOWED_MEMBERS:
        f = state_dir / name
        if not f.is_file():
            lines.append(f"skip member_absent:{name}")
            skipped = True
            continue
        try:
            parsed = json.loads(f.read_text())
            if not isinstance(parsed, dict):
                raise ValueError("not a JSON object")
            lines.append(f"ok member:{name}")
        except (ValueError, OSError):
            lines.append(f"fail member_unparseable:{name}")
            failed = True
    # secret-shaped files other than seckey are a deployment smell, named
    for entry in sorted(state_dir.iterdir(), key=lambda p: p.name):
        if entry.is_file() and _is_excluded(entry.name) and entry.name != "seckey":
            lines.append(f"fail excluded_secret_present:{entry.name}")
            failed = True
    if failed:
        return "fail", lines
    if skipped:
        return "skip", lines
    return "ok", lines
