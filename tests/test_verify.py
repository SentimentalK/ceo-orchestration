"""Tests for tools/verify.py CI detection."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VERIFY = REPO / "tools" / "verify.py"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "verify",
    "GIT_AUTHOR_EMAIL": "verify@example.invalid",
    "GIT_COMMITTER_NAME": "verify",
    "GIT_COMMITTER_EMAIL": "verify@example.invalid",
}


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {**os.environ, **GIT_ENV}
        self.origin = Path(self.tmp.name) / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True, env=self.env)
        self.repo = Path(self.tmp.name) / "work"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("remote", "add", "origin", str(self.origin))
        (self.repo / "README.md").write_text("init\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        self.git("push", "-q", "origin", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True,
                              env=self.env, check=True)

    def sha(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def verify(self, *args, env=None):
        return subprocess.run(
            [sys.executable, str(VERIFY), str(self.repo), self.sha(), "main", *args],
            capture_output=True, text=True, env=env or self.env, timeout=60,
        )

    def fake_gh_failure(self):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / "gh"
        script.write_text("#!/bin/sh\necho 'gh unavailable' >&2\nexit 1\n", encoding="utf-8")
        script.chmod(0o755)
        return {**self.env, "PATH": f"{bin_dir}:{self.env['PATH']}"}

    def add_workflow(self):
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("name: ci\non: push\njobs: {}\n", encoding="utf-8")
        self.git("add", ".github/workflows/ci.yml")
        self.git("commit", "-q", "-m", "ci workflow")
        self.git("push", "-q", "origin", "main")

    def test_no_workflows_reports_not_configured_and_passes(self):
        proc = self.verify()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("on origin/main: yes", proc.stdout)
        self.assertIn("ci: not_configured", proc.stdout)

    def test_require_ci_fails_without_workflows(self):
        proc = self.verify("--require-ci")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("ci: not_configured", proc.stdout)

    def test_uncommitted_workflow_is_not_configured(self):
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "ci.yml").write_text("name: ci\non: push\njobs: {}\n", encoding="utf-8")
        proc = self.verify()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ci: not_configured", proc.stdout)

    def test_file_outside_allowed_scope_fails(self):
        base = self.sha()
        (self.repo / "extra.txt").write_text("x\n", encoding="utf-8")
        self.git("add", "extra.txt")
        self.git("commit", "-q", "-m", "extra")
        self.git("push", "-q", "origin", "main")
        proc = self.verify("--base", base, "--allow", "README.md")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("1 outside the allowed paths", proc.stdout)
        self.assertIn("outside: extra.txt", proc.stdout)

    def test_workflows_with_unavailable_gh_fails(self):
        self.add_workflow()
        proc = self.verify(env=self.fake_gh_failure())
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("ci: could not query", proc.stdout)
        self.assertIn("gh unavailable", proc.stdout)


if __name__ == "__main__":
    unittest.main()
