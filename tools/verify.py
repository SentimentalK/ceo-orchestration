#!/usr/bin/env python3
"""Check that a commit is on the target branch and CI finished green for it. Read-only.

Usage: verify.py <repo path> <sha> <target branch> [--base <sha> --allow <glob> ...] [--require-ci]
With --base and --allow, also list files changed in base..sha outside the allowed
globs (the ticket's writable paths). The target commit's tree decides whether CI
is configured: no .github/workflows *.yml|*.yaml reports `ci: not_configured`,
which passes unless --require-ci is given. With workflows, a failed gh query,
no runs for the SHA, or a run that did not finish success fails the CI check.
Exit 0 only when every check passes.
"""
import fnmatch
import json
import subprocess
import sys


def run(repo, *cmd):
    return subprocess.run(cmd, cwd=repo, capture_output=True, text=True)


def workflows_configured(repo, sha):
    p = run(repo, "git", "ls-tree", "-r", "--name-only", sha, "--", ".github/workflows")
    if p.returncode != 0:
        return None
    return any(name.endswith((".yml", ".yaml"))
               for name in p.stdout.splitlines() if name.strip())


def main():
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    repo, sha, branch, *rest = sys.argv[1:]
    require_ci = "--require-ci" in rest
    rest = [arg for arg in rest if arg != "--require-ci"]
    base = rest[rest.index("--base") + 1] if "--base" in rest else None
    allow = rest[rest.index("--allow") + 1:] if "--allow" in rest else []
    ok = True

    run(repo, "git", "fetch", "--quiet", "origin", branch)
    full = run(repo, "git", "rev-parse", "--verify", f"{sha}^{{commit}}").stdout.strip()
    on_branch = bool(full) and run(
        repo, "git", "merge-base", "--is-ancestor", full, f"origin/{branch}").returncode == 0
    print(f"on origin/{branch}: {'yes' if on_branch else 'NO'}")
    ok &= on_branch

    ci_configured = workflows_configured(repo, full or sha)
    if ci_configured is None:
        print("ci: could not inspect the commit tree")
        ok = False
    elif not ci_configured:
        print("ci: not_configured")
        if require_ci:
            ok = False
    else:
        gh = run(repo, "gh", "run", "list", "--commit", full or sha, "--json",
                 "workflowName,status,conclusion")
        if gh.returncode != 0:
            print(f"ci: could not query ({gh.stderr.strip().splitlines()[-1] if gh.stderr.strip() else 'gh failed'})")
            ok = False
        else:
            runs = json.loads(gh.stdout or "[]")
            if not runs:
                print("ci: no runs for this SHA")
                ok = False
            for r in runs:
                state = r["conclusion"] if r["status"] == "completed" else r["status"]
                print(f"ci: {r['workflowName']}: {state}")
                ok &= state == "success"
    if base and allow:
        changed = run(repo, "git", "diff", "--name-only", f"{base}..{full or sha}").stdout.split()
        outside = [f for f in changed if not any(fnmatch.fnmatch(f, g) for g in allow)]
        print(f"scope: {len(changed)} files changed, {len(outside)} outside the allowed paths")
        for f in outside:
            print(f"  outside: {f}")
        ok &= not outside
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
