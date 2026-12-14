#!/usr/bin/env python3
"""Backup / restore / health CLI for agent-voice local state (section 14).

    python tools/state_backup.py backup  --state-dir DIR --company SLUG --out backup.zip
    python tools/state_backup.py restore --state-dir DIR --company SLUG --from backup.zip [--overwrite]
    python tools/state_backup.py health  --state-dir DIR

Exit codes: backup/restore 0 ok, 2 named refusal (``refused:<code>: ...``
on stderr, nothing written). Health: 0 ok, 1 fail, 2 skip (skip is never
a pass); the last line is a one-line ``SUMMARY: ...``.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_voice.state_backup import (  # noqa: E402
    BackupError, create_backup, health, restore_backup)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("backup", "restore", "health"):
        p = sub.add_parser(name)
        p.add_argument("--state-dir",
                       default=os.environ.get("AGENT_VOICE_STATE",
                                              str(Path.home() / ".agent-voice")))
        if name in ("backup", "restore"):
            p.add_argument("--company", required=True,
                           help="company/tenant slug the archive is bound to")
        if name == "backup":
            p.add_argument("--out", required=True)
        if name == "restore":
            p.add_argument("--from", dest="archive", required=True)
            p.add_argument("--overwrite", action="store_true",
                           help="replace allow-listed members in a non-empty target")
    args = ap.parse_args(argv)
    state_dir = Path(args.state_dir)
    try:
        if args.cmd == "backup":
            man = create_backup(state_dir, Path(args.out), company=args.company)
            print(f"backup ok: {args.out} company={man['company']} "
                  f"members={sorted(man['members'])} excluded={man['excluded']}")
            return 0
        if args.cmd == "restore":
            res = restore_backup(Path(args.archive), state_dir,
                                 company=args.company, overwrite=args.overwrite)
            print(f"restore ok: {sorted(res['restored'])} into {state_dir}")
            return 0
        status, lines = health(state_dir)
        for line in lines:
            print(line)
        print(f"SUMMARY: health={status} state_dir={state_dir}")
        return {"ok": 0, "fail": 1, "skip": 2}[status]
    except BackupError as e:
        print(f"refused:{e.code}: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
