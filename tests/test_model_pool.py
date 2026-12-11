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

    def run_pool(self, *args):
        return subprocess.run(
            [sys.executable, str(MODEL_POOL), *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=60,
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
        self.assertEqual(payload["argv"], ["--all", "--repo", "public", "--json"])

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


if __name__ == "__main__":
    unittest.main()
