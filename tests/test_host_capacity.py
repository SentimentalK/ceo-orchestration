"""Tests for tools/host_capacity.py GPU awareness and concurrency gating."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
HOST_CAPACITY = REPO / "tools" / "host_capacity.py"

_spec = importlib.util.spec_from_file_location("host_capacity", HOST_CAPACITY)
hc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hc)


def _result(value):
    return [{"value": [0, str(value)]}]


def _base_info(**overrides):
    info = {
        "source": "live-probe",
        "host": "node-0",
        "cpus": 12,
        "mem_avail_gb": 32.0,
        "mem_total_gb": 64.0,
        "psi_cpu_some": 0.01,
        "psi_mem_full": 0.0,
        "psi_io_full": 0.0,
        "active_builds": 0,
        "gpu_utilization": None,
        "gpu_mem_utilization": None,
        "gpu_mem_used_gb": None,
        "gpu_mem_total_gb": None,
    }
    info.update(overrides)
    return info


class ProbeVictoriaMetricsTests(unittest.TestCase):
    def _mock_vm(self, mapping):
        def query(vm_url, promql, timeout=5):
            for needle, value in mapping.items():
                if needle in promql:
                    return _result(value) if value is not None else []
            return []

        return mock.patch.object(hc, "vm_query", side_effect=query)

    def test_parses_general_gpu_and_memory_bytes(self):
        mapping = {
            "system.memory.usage": 8 * 1024 ** 3,
            "system.memory.limit": 16 * 1024 ** 3,
            "system.cpu.logical.count": 16,
            '"hw.gpu.task"="general"': 0.42,
            "hw.gpu.memory.usage": 4 * 1024 ** 3,
            "hw.gpu.memory.limit": 8 * 1024 ** 3,
        }
        with self._mock_vm(mapping):
            info = hc.probe_victoriametrics("http://192.0.2.10:8428", "node-0")
        self.assertIsNotNone(info)
        self.assertEqual(info["gpu_utilization"], 0.42)
        self.assertEqual(info["gpu_mem_utilization"], 0.5)
        self.assertEqual(info["gpu_mem_used_gb"], 4.0)
        self.assertEqual(info["gpu_mem_total_gb"], 8.0)

    def test_falls_back_to_unlabelled_gpu_util_and_normalizes_percentage(self):
        mapping = {
            "system.memory.usage": 8 * 1024 ** 3,
            "system.memory.limit": 16 * 1024 ** 3,
            '"hw.gpu.task"="general"': None,
        }
        calls = []

        def query(vm_url, promql, timeout=5):
            calls.append(promql)
            for needle, value in mapping.items():
                if needle in promql:
                    return _result(value) if value is not None else []
            if 'hw.gpu.utilization' in promql:
                return _result(77.5)
            if "hw.gpu.memory.usage" in promql:
                return _result(2 * 1024 ** 3)
            if "hw.gpu.memory.limit" in promql:
                return _result(4 * 1024 ** 3)
            return []

        with mock.patch.object(hc, "vm_query", side_effect=query):
            info = hc.probe_victoriametrics("http://192.0.2.10:8428", "node-0")
        self.assertEqual(info["gpu_utilization"], 0.775)
        self.assertEqual(info["gpu_mem_utilization"], 0.5)
        self.assertTrue(any('"hw.gpu.task"="general"' in q for q in calls))
        self.assertTrue(
            any('hw.gpu.task' not in q and "hw.gpu.utilization" in q for q in calls)
        )

    def test_clamps_gpu_util_and_handles_missing_memory_limit(self):
        mapping = {
            "system.memory.usage": 8 * 1024 ** 3,
            "system.memory.limit": 16 * 1024 ** 3,
            '"hw.gpu.task"="general"': 250.0,
            "hw.gpu.memory.usage": 1024 ** 3,
            "hw.gpu.memory.limit": 0,
        }
        with self._mock_vm(mapping):
            info = hc.probe_victoriametrics("http://192.0.2.10:8428", "node-0")
        self.assertEqual(info["gpu_utilization"], 1.0)
        self.assertIsNone(info["gpu_mem_utilization"])
        self.assertEqual(info["gpu_mem_used_gb"], 1.0)
        self.assertEqual(info["gpu_mem_total_gb"], 0.0)

    def test_no_gpu_series_returns_none_fields(self):
        mapping = {
            "system.memory.usage": 8 * 1024 ** 3,
            "system.memory.limit": 16 * 1024 ** 3,
        }
        with self._mock_vm(mapping):
            info = hc.probe_victoriametrics("http://192.0.2.10:8428", "node-0")
        self.assertIsNone(info["gpu_utilization"])
        self.assertIsNone(info["gpu_mem_utilization"])
        self.assertIsNone(info["gpu_mem_used_gb"])
        self.assertIsNone(info["gpu_mem_total_gb"])


class RecommendConcurrencyTests(unittest.TestCase):
    def test_idle_gpu_keeps_full_baseline(self):
        rec = hc.recommend_concurrency(_base_info(gpu_utilization=0.12, gpu_mem_utilization=0.25))
        self.assertEqual(rec["max_build_workers"], 3)
        self.assertEqual(rec["cargo_build_jobs"], 6)
        self.assertFalse(rec["gpu_throttled"])
        self.assertEqual(rec["gpu_throttle_level"], "none")
        self.assertFalse(rec["prefer_remote"])

    def test_moderate_gpu_throttles(self):
        rec = hc.recommend_concurrency(_base_info(gpu_utilization=0.55, gpu_mem_utilization=0.40))
        self.assertEqual(rec["max_build_workers"], 1)
        self.assertLessEqual(rec["cargo_build_jobs"], 2)
        self.assertTrue(rec["gpu_throttled"])
        self.assertEqual(rec["gpu_throttle_level"], "moderate")
        self.assertTrue(rec["prefer_remote"])

    def test_moderate_vram_only_throttles(self):
        rec = hc.recommend_concurrency(_base_info(gpu_utilization=0.10, gpu_mem_utilization=0.70))
        self.assertEqual(rec["gpu_throttle_level"], "moderate")
        self.assertTrue(rec["prefer_remote"])

    def test_severe_gpu_pauses_local_builds(self):
        rec = hc.recommend_concurrency(_base_info(gpu_utilization=0.82, gpu_mem_utilization=0.61))
        self.assertEqual(rec["max_build_workers"], 0)
        self.assertEqual(rec["cargo_build_jobs"], 1)
        self.assertTrue(rec["gpu_throttled"])
        self.assertEqual(rec["gpu_throttle_level"], "severe")
        self.assertTrue(rec["prefer_remote"])

    def test_severe_vram_only_pauses_local_builds(self):
        rec = hc.recommend_concurrency(_base_info(gpu_utilization=0.10, gpu_mem_utilization=0.90))
        self.assertEqual(rec["max_build_workers"], 0)
        self.assertEqual(rec["gpu_throttle_level"], "severe")

    def test_recovery_restores_full_capacity(self):
        severe = hc.recommend_concurrency(_base_info(gpu_utilization=0.90, gpu_mem_utilization=0.90))
        recovered = hc.recommend_concurrency(_base_info(gpu_utilization=0.05, gpu_mem_utilization=0.05))
        self.assertEqual(severe["gpu_throttle_level"], "severe")
        self.assertEqual(recovered["max_build_workers"], 3)
        self.assertEqual(recovered["cargo_build_jobs"], 6)
        self.assertFalse(recovered["gpu_throttled"])
        self.assertEqual(recovered["gpu_throttle_level"], "none")
        self.assertFalse(recovered["prefer_remote"])

    def test_no_gpu_is_unthrottled(self):
        rec = hc.recommend_concurrency(_base_info())
        self.assertEqual(rec["max_build_workers"], 3)
        self.assertEqual(rec["cargo_build_jobs"], 6)
        self.assertFalse(rec["gpu_throttled"])
        self.assertEqual(rec["gpu_throttle_level"], "none")
        self.assertFalse(rec["prefer_remote"])

    def test_small_host_baseline_preserved(self):
        rec = hc.recommend_concurrency(_base_info(cpus=4, mem_avail_gb=4.0))
        self.assertEqual(rec["max_build_workers"], 1)
        self.assertEqual(rec["cargo_build_jobs"], 2)

    def test_custom_thresholds(self):
        info = _base_info(gpu_utilization=0.60, gpu_mem_utilization=0.30)
        rec = hc.recommend_concurrency(info, max_gpu_util=0.70, severe_gpu_util=0.80)
        self.assertEqual(rec["gpu_throttle_level"], "none")


class MainCliTests(unittest.TestCase):
    def _run_main(self, info, *extra_args):
        out = io.StringIO()
        argv = ["host_capacity.py", "--host", "node-0", "--json", *extra_args]
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(hc, "load_vm_url", return_value=None), \
             mock.patch.object(hc, "probe_live", return_value=(info, None)), \
             contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                hc.main()
        self.assertIsNotNone(ctx.exception.code)
        self.assertIsInstance(ctx.exception.code, int)
        return ctx.exception.code, out.getvalue()

    def test_idle_gpu_exit_zero(self):
        code, out = self._run_main(_base_info(gpu_utilization=0.10, gpu_mem_utilization=0.20))
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["gpu_throttled"])
        self.assertFalse(payload["prefer_remote"])
        self.assertEqual(payload["recommended"]["gpu_throttle_level"], "none")

    def test_moderate_gpu_exit_zero_with_throttle(self):
        code, out = self._run_main(_base_info(gpu_utilization=0.55, gpu_mem_utilization=0.40))
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["gpu_throttled"])
        self.assertTrue(payload["prefer_remote"])
        self.assertEqual(payload["recommended"]["gpu_throttle_level"], "moderate")
        self.assertEqual(payload["recommended"]["max_build_workers"], 1)

    def test_severe_gaming_gpu_exit_one(self):
        code, out = self._run_main(_base_info(gpu_utilization=0.82, gpu_mem_utilization=0.61))
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["gpu_throttled"])
        self.assertTrue(payload["prefer_remote"])
        self.assertEqual(payload["recommended"]["gpu_throttle_level"], "severe")
        self.assertEqual(payload["recommended"]["max_build_workers"], 0)
        self.assertTrue(any("gpu" in r.lower() for r in payload["reasons"]))

    def test_text_output_includes_gpu_info(self):
        out = io.StringIO()
        argv = ["host_capacity.py", "--host", "node-0"]
        info = _base_info(gpu_utilization=0.77, gpu_mem_utilization=0.61)
        with mock.patch.object(sys, "argv", argv), \
             mock.patch.object(hc, "load_vm_url", return_value=None), \
             mock.patch.object(hc, "probe_live", return_value=(info, None)), \
             contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit) as ctx:
                hc.main()
        self.assertEqual(ctx.exception.code, 1)
        text = out.getvalue()
        self.assertIn("gpu=77%/61%", text)
        self.assertIn("throttled=severe", text)
        self.assertIn("prefer_remote=true", text)


class ProbeLiveTests(unittest.TestCase):
    def _run_with_stdout(self, stdout, host="node-0"):
        proc = subprocess.CompletedProcess(args=["sh", "-c"], returncode=0, stdout=stdout, stderr="")
        with mock.patch.object(hc.subprocess, "run", return_value=proc) as run:
            info, err = hc.probe_live(host)
        self.assertIsNone(err)
        self.assertEqual(run.call_count, 1)
        return info

    def test_parses_nvidia_smi_output(self):
        stdout = "\n".join([
            "CPUS=16",
            "MemTotal: 65536000 kB",
            "MemAvailable: 32768000 kB",
            "PSI_cpu_some=1.5",
            "PSI_memory_full=0.0",
            "PSI_io_full=2.0",
            "BUILDS=0",
            "GPU_UTIL=77",
            "GPU_MEM_USED_MB=8192",
            "GPU_MEM_TOTAL_MB=16384",
        ])
        info = self._run_with_stdout(stdout)
        self.assertEqual(info["gpu_utilization"], 0.77)
        self.assertEqual(info["gpu_mem_utilization"], 0.5)
        self.assertEqual(info["gpu_mem_used_gb"], 8.0)
        self.assertEqual(info["gpu_mem_total_gb"], 16.0)

    def test_missing_gpu_sets_none(self):
        stdout = "\n".join([
            "CPUS=8",
            "MemTotal: 32768000 kB",
            "MemAvailable: 16384000 kB",
            "BUILDS=0",
        ])
        info = self._run_with_stdout(stdout)
        self.assertIsNone(info["gpu_utilization"])
        self.assertIsNone(info["gpu_mem_utilization"])
        self.assertIsNone(info["gpu_mem_used_gb"])
        self.assertIsNone(info["gpu_mem_total_gb"])

    def test_live_cmd_contains_optional_nvidia_smi_guard(self):
        self.assertIn("command -v nvidia-smi", hc.LIVE_CMD)
        self.assertIn("utilization.gpu,memory.used,memory.total", hc.LIVE_CMD)

    def test_malformed_gpu_values_become_none(self):
        stdout = "\n".join([
            "CPUS=8",
            "MemTotal: 32768000 kB",
            "MemAvailable: 16384000 kB",
            "BUILDS=0",
            "GPU_UTIL=bad",
            "GPU_MEM_USED_MB=bad",
            "GPU_MEM_TOTAL_MB=bad",
        ])
        info = self._run_with_stdout(stdout)
        self.assertIsNone(info["gpu_utilization"])
        self.assertIsNone(info["gpu_mem_utilization"])


if __name__ == "__main__":
    unittest.main()
