"""Tests for tools/model_pool.py agent-fleet delegation and local fallback."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
MODEL_POOL = REPO / "tools" / "model_pool.py"
EXAMPLE_CONFIG = REPO / "models.example.json"

MOCK_PROBE = '''#!/usr/bin/env python3
import json
import os
import sys

print(json.dumps({"mock": True, "argv": sys.argv[1:]}))
err = os.environ.get("MOCK_PROBE_STDERR")
if err:
    print(err, file=sys.stderr)
sys.exit(int(os.environ.get("MOCK_PROBE_EXIT", "0")))
'''


class ModelPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fleet = Path(self.tmp.name) / "agent-fleet"
        (self.fleet / "tools").mkdir(parents=True)
        (self.fleet / "tools" / "probe.py").write_text(MOCK_PROBE, encoding="utf-8")
        self.env = os.environ.copy()
        self.env.pop("AGENT_FLEET_DIR", None)
        self.env["AGENT_FLEET_DIR"] = str(self.fleet)
        # Keep local fallback deterministic: no live Orca state needed.
        self.env["ORCA_CLI_COMMAND"] = "/bin/false"

    def run_pool(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, str(MODEL_POOL), *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
            cwd=cwd,
        )

    def git_repo(self, name="target", origin="https://github.com/acme/demo.git"):
        repo = Path(self.tmp.name) / name
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        if origin:
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", origin], check=True)
        return repo

    def fake_gh(self, stdout=None, stderr="", exit_code=0):
        bin_dir = Path(self.tmp.name) / "bin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / "gh"
        body = "#!/bin/sh\n"
        if stdout is not None:
            body += f"printf '%s' '{json.dumps(stdout)}'\n"
        if stderr:
            body += f"echo '{stderr}' >&2\n"
        body += f"exit {exit_code}\n"
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"

    def public_only_config(self, extra=None):
        cfg = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        cfg["plans"]["Cheap"] = {
            "agent": "cheap",
            "tier": "pro",
            "allowed_repos": "public_only",
            "models": [{"id": "cheap-1"}],
        }
        cfg["routing"]["Master"].insert(0, "Cheap / cheap-1")
        if extra:
            cfg.update(extra)
        path = Path(self.tmp.name) / "models-public-only.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    def query_repo(self, repo, *args, config=None):
        return self.run_pool(
            "--standalone", "--config", str(config or self.public_only_config()),
            "--role", "Master", "--repo-path", str(repo), "--json", *args,
        )

    def test_role_query_delegates_and_forwards_flags(self):
        proc = self.run_pool(
            "--profile", "lite", "--role", "Master", "--repo", "private",
            "--threshold", "90", "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIs(payload["mock"], True)
        self.assertEqual(
            payload["argv"],
            ["--profile", "lite", "--role", "Master", "--repo", "private",
             "--threshold", "90", "--json"],
        )

    def test_plan_listing_delegates_with_all(self):
        proc = self.run_pool("--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["argv"], ["--all", "--json"])

    def test_delegation_preserves_exit_code_and_stderr(self):
        self.env["MOCK_PROBE_EXIT"] = "1"
        self.env["MOCK_PROBE_STDERR"] = "mock probe failure"
        proc = self.run_pool("--role", "Master", "--repo", "public")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("mock probe failure", proc.stderr)
        self.assertIs(json.loads(proc.stdout.splitlines()[0])["mock"], True)

        self.env["MOCK_PROBE_EXIT"] = "2"
        proc = self.run_pool("--role", "Master")
        self.assertEqual(proc.returncode, 2)

    def test_role_query_without_repo_flags_sends_none(self):
        proc = self.run_pool("--role", "Master", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["argv"], ["--role", "Master", "--json"])

    def test_repo_path_forwarded_to_probe(self):
        repo = self.git_repo()
        proc = self.run_pool("--role", "Master", "--repo-path", str(repo), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout)["argv"],
            ["--role", "Master", "--repo-path", str(repo), "--json"],
        )

    def test_repo_path_public_verified_by_gh(self):
        self.fake_gh({"isPrivate": False, "visibility": "public"})
        proc = self.query_repo(self.git_repo())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "public")
        self.assertEqual(payload["visibility_source"], "gh_verified")
        self.assertEqual(payload["repo"], "public")
        self.assertIn("Cheap", [c["plan"] for c in payload["candidates"]])

    def test_repo_path_private_verified_by_gh_filters_public_only(self):
        self.fake_gh({"isPrivate": True, "visibility": "private"})
        proc = self.query_repo(self.git_repo())
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "private")
        self.assertEqual(payload["visibility_source"], "gh_verified")
        self.assertNotIn("Cheap", [c["plan"] for c in payload["candidates"]])
        skipped = {s["entry"]: s["reason"] for s in payload["skipped"]}
        self.assertIn("disallowed for this repo", skipped["Cheap / cheap-1"])

    def test_repo_path_unverifiable_fails_closed_to_private(self):
        repo = self.git_repo(origin=None)
        proc = self.query_repo(repo)
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "private")
        self.assertEqual(payload["visibility_source"], "fail_closed_unverified")
        self.assertNotIn("Cheap", [c["plan"] for c in payload["candidates"]])

    def test_repo_path_unverifiable_gh_failure_fails_closed(self):
        self.fake_gh(stderr="gh: not authenticated", exit_code=1)
        proc = self.query_repo(self.git_repo())
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "private")
        self.assertEqual(payload["visibility_source"], "fail_closed_unverified")

    def test_repo_path_local_exemption_allows_public_only(self):
        cfg = self.public_only_config({
            "repos": {"acme/demo": {"visibility": "private", "allow_public_models": True}},
        })
        proc = self.query_repo(self.git_repo(), config=cfg)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "private")
        self.assertEqual(payload["repo"], "private")
        self.assertEqual(payload["visibility_source"], "local_exemption")
        self.assertIn("Cheap", [c["plan"] for c in payload["candidates"]])

    def test_explicit_private_filters_even_when_path_is_public(self):
        self.fake_gh({"isPrivate": False, "visibility": "public"})
        proc = self.query_repo(self.git_repo(), "--repo", "private")
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo"], "private")
        self.assertEqual(payload["repo_visibility"], "public")
        self.assertNotIn("Cheap", [c["plan"] for c in payload["candidates"]])

    def test_gh_without_visibility_fields_fails_closed(self):
        self.fake_gh({})
        proc = self.query_repo(self.git_repo())
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "private")
        self.assertEqual(payload["visibility_source"], "fail_closed_unverified")

    def test_slug_key_is_case_insensitive(self):
        cfg = self.public_only_config({
            "repos": {"ACME/DEMO": {"visibility": "private", "allow_public_models": True}},
        })
        proc = self.query_repo(self.git_repo(), config=cfg)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["visibility_source"], "local_exemption")
        self.assertIn("Cheap", [c["plan"] for c in payload["candidates"]])

    def test_tilde_path_key_is_expanded(self):
        self.env["HOME"] = self.tmp.name
        cfg = self.public_only_config({
            "repos": {"~/target": {"visibility": "private", "allow_public_models": True}},
        })
        proc = self.query_repo(self.git_repo(), config=cfg)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["visibility_source"], "local_exemption")

    def test_relative_path_key_is_resolved(self):
        cfg = self.public_only_config({
            "repos": {"target": {"visibility": "private", "allow_public_models": True}},
        })
        repo = self.git_repo()
        proc = self.run_pool(
            "--standalone", "--config", str(cfg), "--role", "Master",
            "--repo-path", str(repo), "--json", cwd=self.tmp.name,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["visibility_source"], "local_exemption")

    def test_repo_path_local_exemption_requires_allow_public_models(self):
        self.fake_gh({"isPrivate": True, "visibility": "private"})
        cfg = self.public_only_config({
            "repos": {"acme/demo": {"visibility": "public"}},
        })
        proc = self.query_repo(self.git_repo(), config=cfg)
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["repo_visibility"], "private")
        self.assertEqual(payload["visibility_source"], "gh_verified")

    def test_explicit_public_conflicts_with_failed_closed_private(self):
        repo = self.git_repo(origin=None)
        proc = self.query_repo(repo, "--repo", "public")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("conflicting repo visibility", proc.stderr)

    def test_repo_path_not_a_directory_exits_2(self):
        missing = Path(self.tmp.name) / "missing-repo"
        proc = self.query_repo(missing)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--repo-path is not a directory", proc.stderr)

    def test_explicit_config_bypasses_delegation(self):
        proc = self.run_pool("--config", str(EXAMPLE_CONFIG), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertNotIn("mock", payload)
        self.assertIn("plans", payload)

    def test_standalone_flag_bypasses_delegation(self):
        proc = self.run_pool("--standalone", "--config", str(EXAMPLE_CONFIG), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertNotIn("mock", payload)
        self.assertIn("plans", payload)

    def test_local_fallback_when_agent_fleet_absent(self):
        self.env["AGENT_FLEET_DIR"] = str(Path(self.tmp.name) / "missing-fleet")
        proc = self.run_pool("--config", str(EXAMPLE_CONFIG), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertNotIn("mock", payload)
        self.assertIn("plans", payload)

    def test_find_fleet_probe_uses_env_dir_and_ignores_missing(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("model_pool_under_test", MODEL_POOL)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with mock.patch.dict(os.environ, {"AGENT_FLEET_DIR": str(Path(self.tmp.name) / "missing")}):
            self.assertIsNone(mod.find_fleet_probe())
        with mock.patch.dict(os.environ, {"AGENT_FLEET_DIR": str(self.fleet)}):
            self.assertEqual(mod.find_fleet_probe(), self.fleet / "tools" / "probe.py")

    def test_cognitive_tier_and_task_nature_forwarded(self):
        proc = self.run_pool(
            "--profile", "pro", "--role", "Master", "--task-nature", "design",
            "--cognitive-tier", "brain", "--repo", "private", "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIs(payload["mock"], True)
        self.assertEqual(
            payload["argv"],
            ["--profile", "pro", "--role", "Master", "--task-nature", "design",
             "--cognitive-tier", "brain", "--repo", "private", "--json"],
        )

    def test_task_nature_only_delegates_without_all(self):
        proc = self.run_pool("--task-nature", "research", "--repo", "public", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(
            payload["argv"], ["--task-nature", "research", "--repo", "public", "--json"]
        )

    def test_cognitive_tier_without_role_rejected_before_delegation(self):
        proc = self.run_pool("--cognitive-tier", "brain")
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("mock", proc.stdout)
        self.assertIn("--cognitive-tier requires --role or --task-nature", proc.stderr)

    def test_standalone_invalid_inputs_exit_2(self):
        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG),
            "--task-nature", "nonsense",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unknown task nature", proc.stderr)

        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG),
            "--role", "nonexistent-role",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("unknown role", proc.stderr)

    def test_standalone_role_alias_infers_brain_tier(self):
        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG),
            "--role", "research", "--repo", "public", "--json",
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["profile"], "brain")
        self.assertEqual(payload["role"], "调研")
        self.assertEqual(payload["cognitive_tier"], "brain")
        self.assertEqual(payload["cognitive_tier_source"], "role")

    def test_standalone_matrix_resolution(self):
        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG),
            "--task-nature", "research", "--repo", "public", "--json",
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["profile"], "brain")
        self.assertEqual(payload["role"], "调研")
        self.assertEqual(payload["cognitive_tier"], "brain")
        self.assertEqual(payload["profile_source"], "matrix")

        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG),
            "--task-nature", "implement", "--repo", "private", "--json",
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["profile"], "pro")

        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG),
            "--cognitive-tier", "hands", "--role", "Master", "--repo", "public", "--json",
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["profile"], "lite")

    def test_standalone_legacy_unchanged(self):
        proc = self.run_pool(
            "--standalone", "--config", str(EXAMPLE_CONFIG), "--role", "Master",
            "--repo", "public", "--json",
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertIsNone(payload["profile"])
        self.assertIsNone(payload["cognitive_tier"])
        self.assertEqual(payload["routing_warnings"], [])

    def test_standalone_fails_closed_without_matrix(self):
        cfg = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        del cfg["profile_matrix"]
        tmp_cfg = Path(self.tmp.name) / "models-no-matrix.json"
        tmp_cfg.write_text(json.dumps(cfg), encoding="utf-8")

        proc = self.run_pool(
            "--standalone", "--config", str(tmp_cfg),
            "--cognitive-tier", "brain", "--role", "Master",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("profile_matrix", proc.stderr)

    def test_standalone_private_brain_excludes_public_only_and_non_all(self):
        cfg = json.loads(EXAMPLE_CONFIG.read_text(encoding="utf-8"))
        cfg["plans"]["Cheap"] = {
            "agent": "cheap",
            "tier": "pro",
            "allowed_repos": "public_only",
        }
        cfg["plans"]["TypoRepo"] = {
            "agent": "typo",
            "tier": "pro",
            "allowed_repos": "public",
        }
        cfg["profiles"]["brain"]["routing"]["Master"].insert(0, "Cheap / cheap-1")
        cfg["profiles"]["brain"]["routing"]["Master"].insert(1, "TypoRepo / typo-1")
        tmp_cfg = Path(self.tmp.name) / "models-with-cheap.json"
        tmp_cfg.write_text(json.dumps(cfg), encoding="utf-8")

        proc = self.run_pool(
            "--standalone", "--config", str(tmp_cfg),
            "--cognitive-tier", "brain", "--role", "Master", "--repo", "private", "--json",
        )
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["profile"], "brain")
        candidate_plans = [c["plan"] for c in payload["candidates"]]
        self.assertNotIn("Cheap", candidate_plans)
        self.assertNotIn("TypoRepo", candidate_plans)
        skipped = {s["entry"]: s["reason"] for s in payload["skipped"]}
        self.assertIn("Cheap / cheap-1", skipped)
        self.assertIn("disallowed for this repo", skipped["Cheap / cheap-1"])
        self.assertIn("TypoRepo / typo-1", skipped)
        self.assertIn("disallowed for this repo", skipped["TypoRepo / typo-1"])


if __name__ == "__main__":
    unittest.main()
