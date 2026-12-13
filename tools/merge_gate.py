#!/usr/bin/env python3
"""Mechanical pre-merge gate for a feature branch. Read-only.

Usage:
  merge_gate.py --repo-path PATH [--base main|master] [--test-cmd CMD ...]
                [--review-dispatch ID] [--impl-dispatch ID] [--tier s|m|l] [--json]

Checks that HEAD is not a target branch, the worktree is clean, every --test-cmd
exits 0 from the repo root, and (tier m|l) the Review Dispatch is present and
different from the implementation Dispatch. Exits 0 only when every check passes;
exits 2 on argument errors.
"""
import argparse
import json
import subprocess
import sys
from pathlib import Path

TEST_TIMEOUT_S = 1800
TARGET_BRANCHES = ("main", "master")
DETAIL_PATHS = 5
REVIEW_TIERS = ("m", "l")


def run(repo, *cmd):
    return subprocess.run(cmd, cwd=repo, capture_output=True, text=True)


def check_branch(repo, base):
    p = run(repo, "git", "rev-parse", "--abbrev-ref", "HEAD")
    branch = p.stdout.strip()
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip().splitlines()
        return {"name": "branch", "ok": False, "detail": detail[0] if detail else "not a git repository",
                "skipped": False}, branch
    if not branch or branch == "HEAD":
        return {"name": "branch", "ok": False, "detail": "detached HEAD", "skipped": False}, branch
    if branch in TARGET_BRANCHES or branch == base:
        return {"name": "branch", "ok": False, "detail": f"on target branch {branch}", "skipped": False}, branch
    return {"name": "branch", "ok": True, "detail": branch, "skipped": False}, branch


def check_clean(repo):
    p = run(repo, "git", "status", "--porcelain")
    if p.returncode != 0:
        return {"name": "clean", "ok": False, "detail": "git status failed", "skipped": False}
    lines = [line for line in p.stdout.splitlines() if line.strip()]
    if not lines:
        return {"name": "clean", "ok": True, "detail": "worktree clean", "skipped": False}
    paths = [line[3:] for line in lines[:DETAIL_PATHS]]
    more = "" if len(lines) <= DETAIL_PATHS else f" (+{len(lines) - DETAIL_PATHS} more)"
    return {"name": "clean", "ok": False, "detail": f"{len(lines)} changed: {', '.join(paths)}{more}",
            "skipped": False}


def check_tests(repo, commands):
    if not commands:
        return {"name": "tests", "ok": True, "detail": "no --test-cmd", "skipped": True}
    failed, passed = [], 0
    for cmd in commands:
        try:
            p = subprocess.run(["sh", "-c", cmd], cwd=repo, capture_output=True, text=True,
                               timeout=TEST_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            failed.append(f"`{cmd}` timed out after {TEST_TIMEOUT_S}s")
            continue
        if p.returncode != 0:
            failed.append(f"`{cmd}` exit {p.returncode}")
        else:
            passed += 1
    if failed:
        return {"name": "tests", "ok": False, "detail": "; ".join(failed), "skipped": False}
    return {"name": "tests", "ok": True, "detail": f"{passed} command(s) passed", "skipped": False}


def check_review(tier, review_dispatch, impl_dispatch):
    if tier not in REVIEW_TIERS:
        return {"name": "review", "ok": True, "detail": f"tier {tier}: review dispatch not required",
                "skipped": True}
    review = (review_dispatch or "").strip()
    impl = (impl_dispatch or "").strip()
    if not review:
        return {"name": "review", "ok": False, "detail": "no --review-dispatch: independence unproven",
                "skipped": False}
    if not impl:
        return {"name": "review", "ok": False, "detail": "no --impl-dispatch: independence unproven",
                "skipped": False}
    if review == impl:
        return {"name": "review", "ok": False,
                "detail": f"review dispatch {review} is the implementation dispatch", "skipped": False}
    return {"name": "review", "ok": True, "detail": f"independent review {review}", "skipped": False}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-path", default=None)
    ap.add_argument("--base", choices=TARGET_BRANCHES, default="main")
    ap.add_argument("--test-cmd", action="append", default=[])
    ap.add_argument("--review-dispatch", default=None)
    ap.add_argument("--impl-dispatch", default=None)
    ap.add_argument("--tier", choices=("s", "m", "l"), default="s")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    if not args.repo_path:
        print("--repo-path is required", file=sys.stderr)
        return 2
    repo = Path(args.repo_path).expanduser()
    if not repo.is_dir():
        print(f"not a directory: {args.repo_path}", file=sys.stderr)
        return 2
    repo = repo.resolve()

    branch_check, branch = check_branch(repo, args.base)
    checks = [
        branch_check,
        check_clean(repo),
        check_tests(repo, args.test_cmd),
        check_review(args.tier, args.review_dispatch, args.impl_dispatch),
    ]
    ok = all(c["ok"] for c in checks)

    if args.as_json:
        print(json.dumps({
            "ok": ok,
            "repo_path": str(repo),
            "branch": branch,
            "tier": args.tier,
            "checks": checks,
        }, ensure_ascii=False, indent=2))
    else:
        for c in checks:
            print(f"{'ok' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}")
        print(f"merge_gate: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
