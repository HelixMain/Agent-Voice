# Security sweep (checklist §13) — agent-voice

Run 2026-12-14 against commit `08cbf33`. Commands are included so the
sweep can be repeated. Scope: this repo only.

## 1. Secret scan — clean

```
grep -rInE "(BEGIN (RSA|OPENSSH|EC|PGP) PRIVATE KEY|nsec1[0-9a-z]{20,}|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})" \
  --exclude-dir=.git --exclude-dir=__pycache__ .
git grep -IE "nsec1[a-z0-9]{20,}|BEGIN .*PRIVATE KEY|ghp_[A-Za-z0-9]{20,}" $(git rev-list --all) --
find . -name ".env*" -not -path "./.git/*"
```

Result: no key material, no tokens, no `.env` files, and nothing in the
full 76-commit history. The only literal matches are documentation text
(`src/agent_voice/__main__.py:18` explains `NIPAE_NSEC` may be hex or
`nsec1`) and `${DEEPSEEK_API_KEY}` indirection in
`deploy/zeroclaw/config.toml.example:13`. Env names only in docs; values
never recorded.

## 2. Dependency check — clean today

```
python -m pip check                      -> No broken requirements found.
python -m pip freeze | grep -v '^-e '    -> 84 pinned distributions
pip-audit -r <that freeze> --no-deps      -> No known vulnerabilities found
```

Hand-pinned sibling repos (all commit-pinned, never a branch):

| Package | Pin | Note |
|---|---|---|
| agent-phone | `HelixMain/Agent-phone@2c4f356` | carries `parse_signal_verified` (fixed this session) |
| minipae | `HelixMain/Minipae@617aa98` | memory substrate |
| sid-character-engine | `HelixMain/sid-character-engine@947f9f5` | optional avatar, commented pin |

`sid_render_adapters` is consumed but **not yet in the shared venv** — the
avatar-delivery tests skip without it. That is an install item, not a pin.

## 3. Authorization map (who may do what, and where it is enforced)

| Action | Enforced at | Rule |
|---|---|---|
| Accept a signal at all | `endpoint.py:361` | no verified parser ⇒ every event dropped (fail closed) |
| Authenticate the sender | `endpoint.py:366` | sender = inner seal signer, never the outer wrap key |
| Legacy one-layer wraps | `endpoint.py:374` / `143` | accepted only until 2027-01-01, or explicit `=1`; invalid value rejects |
| **Offer** (bind caller) | `endpoint.py:385-390` | first verified sender wins; a second sender for the same call is dropped |
| **Answer** publish | `endpoint.py:610` | 1-layer wrap to the verified caller only, carries `session:<id>` |
| **ICE** | `endpoint.py:392` + `794-812` | must match the bound caller; unknown or foreign call ids dropped before `addIceCandidate` |
| **Resume** | `endpoint.py:638-665` | same verified sender as the original offer, session must be in grace; any doubt starts a new session |
| **Hangup / teardown** | `endpoint.py:392`, `817` | only the bound caller may end it; explicit hangup skips the grace window |
| Peer-state driven close | `endpoint.py:621`, `667` | grace or close, but never re-binds a caller |
| **Memory read** (per call) | `endpoint.py:328-335` → `card_memory.py:79` | namespace `mem/card/<card_id>/`, card id from the loaded CARD; no id ⇒ no memory |
| **Memory write** (per session) | `endpoint.py:752` → `card_memory.py:120` | one bounded learning per session, same namespace |
| HTTP bridge `/health`, `/prompt`, `/chat` | `http_server.py:122-145` | loopback bind only (127.0.0.1); no token, no remote reach |
| Caller identity | `caller/index.html:51` | fresh ephemeral keypair per page load; nothing stored |
| Avatar clip | SID `sid-render/delivery/1` | per-clip bearer token, constant-time compare, expires; agent-voice only passes the env through |

Unauthenticated by design today, and named as such:

- the **caller page has no caller authentication** (checklist item
  "Browser authentication for the caller" is still open) — anyone holding
  the `?npub=` link can place a call;
- the **HTTP bridge trusts any local process** on loopback;
- **card memory** is read/written on the strength of the CARD's own id; the
  acting-hash binding is only verified when `AGENT_VOICE_VERIFY_BINDING=1`.

## 4. Residual risks and recommendations

1. **Caller authentication is now enforced** on the signalling path (see
   `docs/caller-authentication.md`): verified sender per signal, call/session
   binding per pubkey, CARD binding on by default, structured refusals.
   What remains is **authorization**: any npub with a valid signature can
   still open a fresh call. A signed invite (QR token) or allow-list is the
   open item, and it needs a decision on the key that signs invites.
2. **Bridge token**: give `/chat` a shared secret header (`AGENT_VOICE_HTTP_TOKEN`)
   so a compromised local process cannot talk as the business.
3. **Legacy wraps** disappear automatically on 2027-01-01; until then the
   caller page still emits them, so migrating the page is the prerequisite
   for removing the window early.
4. **Transitive deps** are unpinned (only siblings are). The audit is clean
   today; a lockfile would make "clean today" reproducible.
5. **Model downloads** on first start are HTTPS from the vendor, unhashed
   locally; pre-seeding the cache on the deploy host avoids the fetch.
