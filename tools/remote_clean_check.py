#!/usr/bin/env python3
"""Snapshot a remote host before borrowing it and diff on teardown.

Prevents silent server pollution when borrowing an idle machine across long
sessions or context compactions.

Usage:
  python3 tools/remote_clean_check.py snapshot --host mtl0 --project echolet
  python3 tools/remote_clean_check.py check    --host mtl0 --project echolet

Exit codes:
  0  snapshot written, or check found zero residual drift
  1  check found residual packages, repos, worktrees, or toolchains
  2  SSH/probe failure or missing baseline
"""
import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path

STATE_DIR = Path.home() / ".local" / "state" / "ceo-remote-lease"

PROBE_SH = r"""
set -u
echo "=== PKGS ==="
if command -v dpkg-query >/dev/null 2>&1; then
  dpkg-query -W -f='${Package}\n' 2>/dev/null | sort -u
fi
echo "=== CODES ==="
for d in "$HOME/codes" "/home/orca/codes"; do
  if [ -d "$d" ]; then
    ls -1 "$d" 2>/dev/null | sed "s|^|$d/|"
  fi
done | sort -u
echo "=== WORKTREES ==="
for d in "$HOME/orca/workspaces" "/home/orca/orca/workspaces"; do
  if [ -d "$d" ]; then
    find "$d" -maxdepth 2 -mindepth 1 -type d 2>/dev/null
  fi
done | sort -u
echo "=== TOOLCHAINS ==="
for p in "$HOME/.cargo" "$HOME/.rustup" "/home/orca/.cargo" "/home/orca/.rustup"; do
  [ -e "$p" ] && echo "$p"
done | sort -u
echo "=== END ==="
"""


def run_probe(host):
    if host in ("local", "localhost"):
        cmd = ["sh", "-c", PROBE_SH]
    else:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, PROBE_SH]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return None, f"probe failed on {host} (rc={proc.returncode}): {err}"

    sections = {"pkgs": [], "codes": [], "worktrees": [], "toolchains": []}
    cur = None
    mapping = {
        "=== PKGS ===": "pkgs",
        "=== CODES ===": "codes",
        "=== WORKTREES ===": "worktrees",
        "=== TOOLCHAINS ===": "toolchains",
        "=== END ===": None,
    }
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s in mapping:
            cur = mapping[s]
            continue
        if cur and s:
            sections[cur].append(s)
    return sections, None


def baseline_path(host, project, override=None):
    if override:
        return Path(override)
    safe_host = "".join(c if c.isalnum() or c in "-_." else "_" for c in host)
    safe_proj = "".join(c if c.isalnum() or c in "-_." else "_" for c in project)
    return STATE_DIR / f"{safe_host}-{safe_proj}.json"


def cmd_snapshot(args):
    data, err = run_probe(args.host)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(2)
    path = baseline_path(args.host, args.project, args.baseline)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "host": args.host,
        "project": args.project,
        "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        **data,
    }
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    print(
        f"snapshot saved: {path} "
        f"(pkgs={len(data['pkgs'])}, codes={len(data['codes'])}, "
        f"worktrees={len(data['worktrees'])}, toolchains={len(data['toolchains'])})"
    )


def cmd_check(args):
    path = baseline_path(args.host, args.project, args.baseline)
    if not path.is_file():
        print(f"ERROR: baseline not found: {path}", file=sys.stderr)
        sys.exit(2)
    base = json.loads(path.read_text())
    curr, err = run_probe(args.host)
    if err:
        print(f"ERROR: {err}", file=sys.stderr)
        sys.exit(2)

    drift = {}
    for key in ("pkgs", "codes", "worktrees", "toolchains"):
        added = sorted(set(curr[key]) - set(base.get(key, [])))
        if added:
            drift[key] = added

    if not drift:
        print(f"ok: {args.host} matches baseline ({path.name})")
        sys.exit(0)

    print(f"DRIFT DETECTED on {args.host} relative to {path}:")
    for key in ("codes", "worktrees", "toolchains"):
        if key in drift:
            print(f"  +{key} ({len(drift[key])}):")
            for item in drift[key]:
                print(f"    {item}")
    if "pkgs" in drift:
        pkgs = drift["pkgs"]
        print(f"  +pkgs ({len(pkgs)}): {' '.join(pkgs[:20])}{' ...' if len(pkgs) > 20 else ''}")
        print(f"  suggested purge: sudo apt-get purge -y {' '.join(pkgs)} && sudo apt-get autoremove -y")
    sys.exit(1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("snapshot", "check"):
        sp = sub.add_parser(name)
        sp.add_argument("--host", required=True)
        sp.add_argument("--project", required=True)
        sp.add_argument("--baseline", help="Override baseline JSON path")
    args = p.parse_args()
    if args.cmd == "snapshot":
        cmd_snapshot(args)
    else:
        cmd_check(args)


if __name__ == "__main__":
    main()
