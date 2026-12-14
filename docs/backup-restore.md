# Backup, restore, health (MASTER §14) — agent-voice

What is durable here, from this repo's own code:

| State | Where it lives | In backup? |
|---|---|---|
| Identity private key (`seckey`, 0600) | `<AGENT_VOICE_STATE>/seckey` — the only file the endpoint writes | **Never.** Excluded by name; no private key, credential or relay secret enters an archive |
| Pronunciation overrides, compiled card copy | operator files in the state dir (`pronunciation.json`, `card.json`) | **Yes** — the allow-list (`agent_voice.state_backup.ALLOWED_MEMBERS`) |
| Invite-token replay ledger | in-memory only (`invite_gate.py`) | No — nothing on disk to save; a restored process starts with an empty ledger |
| Live sessions / SDP / audio | in-memory / ephemeral | No |
| CARD identity binding | published to Nostr (kind:0 + canonical record) | No — re-published at startup |
| Card memory (caller preferences) | external memory service (NIPAE client) | No — not a local file in this repo |

## Backup and restore

```
python tools/state_backup.py backup  --state-dir DIR --company SLUG --out backup.zip
python tools/state_backup.py restore --state-dir DIR --company SLUG --from backup.zip [--overwrite]
```

The archive is a zip holding `manifest.json` (schema
`helix.agent-voice-backup/1`, schema_version, company, unix
`created_at`, per-member SHA-256 + size, excluded names) plus the
allow-listed member files. Restore verifies the manifest, company,
schema version and **every** member hash before writing a single byte,
and refuses by stable code: `corrupt_archive`, `missing_manifest`,
`unsupported_schema`, `unsupported_schema_version` (no migration from
that version is implemented — it says so), `wrong_company`,
`missing_member`, `hash_mismatch`, `excluded_member` (anything in the
archive that is not allow-listed, e.g. a smuggled `seckey`), and
`non_empty_target` (unless `--overwrite`, which replaces only
allow-listed members and leaves unrelated files untouched).

## Health check

```
python tools/state_backup.py health --state-dir DIR
```

One line per check plus a final `SUMMARY: health=...` line. Exit codes:
`0` = ok, `1` = fail, `2` = skip. **Skip is never a pass**: an
env-managed `AGENT_VOICE_SECKEY` or an absent optional member reports
`skip`, not `ok`. Checks: state dir exists; seckey is 32-byte hex and
0600 (its value is never printed); allow-listed members present parse
as JSON objects; no secret-shaped files (`*.key`, `*secret*`,
`*credential*`) sitting in the state dir.

## Migration / version check

The on-disk state written at `c9cbfd3` still loads at HEAD:
`seckey` is bare 64-hex, 0600, exactly as that code wrote it, and the
loader returns the same key without rewriting the file (proven by
`test_previous_head_state_file_still_loads`; the §14 clean-install run
also proved carry-over with the archived previous `src/`). Backup
manifests carry `schema_version=1`; a newer version is refused by name
(`unsupported_schema_version`) rather than silently mis-restored.

## Honest limits

- Single host, local files only. No off-host storage, rotation,
  encryption or signing of archives today — anyone with the zip can
  read the (non-secret) config members; protect the file accordingly.
  The seckey is deliberately absent and must be moved by hand (0600).
- Restore does not resurrect in-memory or remote state: replay ledger
  starts empty (a not-yet-expired token could be replayed once after a
  restore — tokens are short-lived), sessions start fresh, and the
  CARD binding re-publishes at next startup.
- If the endpoint itself ever gains new durable local files, they must
  be added to `ALLOWED_MEMBERS` (or the excluded list) deliberately —
  anything not allow-listed is simply not archived.
