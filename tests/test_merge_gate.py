"""Tests for tools/merge_gate.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MERGE_GATE = REPO / "tools" / "merge_gate.py"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "gate",
    "GIT_AUTHOR_EMAIL": "gate@example.invalid",
    "GIT_COMMITTER_NAME": "gate",
    "GIT_COMMITTER_EMAIL": "gate@example.invalid",
}


class MergeGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        self.env = {**os.environ, **GIT_ENV}
        self.git("init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("init\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True,
                              env=self.env, check=True)

    def gate(self, *args):
        return subprocess.run(
            [sys.executable, str(MERGE_GATE), "--repo-path", str(self.repo), *args],
            capture_output=True, text=True, env=self.env, timeout=60,
        )

    def feature_branch(self):
        self.git("checkout", "-q", "-b", "feature")

    def test_missing_repo_path_exits_2(self):
        proc = subprocess.run([sys.executable, str(MERGE_GATE), "--tier", "s"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2)

    def test_nonexistent_repo_path_exits_2(self):
        proc = subprocess.run(
            [sys.executable, str(MERGE_GATE), "--repo-path", str(Path(self.tmp.name) / "missing")],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not a directory", proc.stderr)

    def test_main_branch_fails(self):
        proc = self.gate("--tier", "s")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL branch", proc.stdout)
        self.assertIn("merge_gate: FAIL", proc.stdout)

    def test_dirty_worktree_fails(self):
        self.feature_branch()
        (self.repo / "extra.txt").write_text("x\n", encoding="utf-8")
        proc = self.gate("--tier", "s")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL clean", proc.stdout)
        self.assertIn("extra.txt", proc.stdout)

    def test_failing_test_command_fails(self):
        self.feature_branch()
        proc = self.gate("--tier", "s", "--test-cmd", "exit 3")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL tests", proc.stdout)
        self.assertIn("exit 3", proc.stdout)

    def test_all_checks_pass(self):
        self.feature_branch()
        proc = self.gate("--tier", "s", "--test-cmd", "true", "--test-cmd", "test -f README.md")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ok branch", proc.stdout)
        self.assertIn("merge_gate: PASS", proc.stdout)

    def test_detached_head_fails(self):
        self.feature_branch()
        self.git("checkout", "-q", "--detach")
        proc = self.gate("--tier", "s")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL branch", proc.stdout)
        self.assertIn("detached HEAD", proc.stdout)

    def test_base_master_on_master_branch_fails(self):
        self.git("checkout", "-q", "-b", "master")
        proc = self.gate("--base", "master")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL branch", proc.stdout)
        self.assertIn("master", proc.stdout)

    def test_tier_l_requires_review_dispatch(self):
        self.feature_branch()
        proc = self.gate("--tier", "l", "--test-cmd", "true")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL review", proc.stdout)

    def test_tier_m_requires_review_dispatch(self):
        self.feature_branch()
        proc = self.gate("--tier", "m")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL review", proc.stdout)

    def test_tier_m_requires_impl_dispatch(self):
        self.feature_branch()
        proc = self.gate("--tier", "m", "--review-dispatch", "ctx_review")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL review", proc.stdout)

    def test_tier_m_review_must_differ_from_impl(self):
        self.feature_branch()
        proc = self.gate("--tier", "m", "--review-dispatch", "ctx_same", "--impl-dispatch", "ctx_same")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FAIL review", proc.stdout)

    def test_tier_m_independent_review_passes(self):
        self.feature_branch()
        proc = self.gate("--tier", "m", "--review-dispatch", "ctx_review",
                         "--impl-dispatch", "ctx_impl", "--test-cmd", "true")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_tier_s_skips_review_check(self):
        self.feature_branch()
        proc = self.gate("--tier", "s", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        checks = {c["name"]: c for c in json.loads(proc.stdout)["checks"]}
        self.assertTrue(checks["review"]["skipped"])
        self.assertTrue(checks["tests"]["skipped"])

    def test_json_shape(self):
        self.feature_branch()
        proc = self.gate("--tier", "m", "--review-dispatch", "ctx_review",
                         "--impl-dispatch", "ctx_impl", "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(set(payload), {"ok", "repo_path", "branch", "tier", "checks"})
        self.assertEqual(payload["ok"], True)
        self.assertEqual(payload["branch"], "feature")
        self.assertEqual(payload["tier"], "m")
        self.assertEqual([c["name"] for c in payload["checks"]], ["branch", "clean", "tests", "review"])
        for check in payload["checks"]:
            self.assertEqual(set(check), {"name", "ok", "detail", "skipped"})
        self.assertTrue(all(c["ok"] for c in payload["checks"]))


if __name__ == "__main__":
    unittest.main()
