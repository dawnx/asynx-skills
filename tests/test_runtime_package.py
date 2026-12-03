"""Exercise the shipped entrypoints away from this checkout and its dependencies."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv

ROOT = Path(__file__).resolve().parents[1]


class RuntimePackageTests(unittest.TestCase):
    def test_standalone_skill_runs_from_an_unrelated_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            installed = root / "downloaded-skill"
            shutil.copytree(ROOT / "skills/asynx", installed, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build"))
            environment = {key: value for key, value in os.environ.items() if not key.startswith("ASYNX_") and key != "PYTHONPATH"}
            output = subprocess.run(
                [sys.executable, str(installed / "scripts/asynx.py"), "contract", "status"],
                cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", check=True,
            )
            self.assertTrue(json.loads(output.stdout)["contract_api_version"])

    @unittest.skipUnless(os.environ.get("ASYNX_TEST_WHEEL"), "set ASYNX_TEST_WHEEL to the explicitly built runtime wheel")
    def test_installed_wheel_console_and_module_share_the_shipped_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            venv.EnvBuilder(with_pip=True).create(root / "env")
            binaries = root / "env" / ("Scripts" if os.name == "nt" else "bin")
            python = binaries / ("python.exe" if os.name == "nt" else "python")
            command = binaries / ("asynx.exe" if os.name == "nt" else "asynx")
            environment = {key: value for key, value in os.environ.items() if not key.startswith("ASYNX_") and key != "PYTHONPATH"}
            subprocess.run(
                [str(python), "-m", "pip", "install", "--no-index", "--no-deps", os.environ["ASYNX_TEST_WHEEL"]],
                cwd=root, env=environment, capture_output=True, check=True,
            )
            results = []
            for executable in ([str(command)], [str(python), "-m", "asxlib"]):
                result = subprocess.run(
                    [*executable, "contract", "status"], cwd=root, env=environment,
                    capture_output=True, text=True, encoding="utf-8", check=True,
                )
                results.append(json.loads(result.stdout))
            self.assertTrue(results[0]["contract_api_version"])
            self.assertEqual(results[0], results[1])
            # Missing credentials should lead to browser login, including in the standalone wheel.
            result = subprocess.run(
                [str(command), "models"], cwd=root, env={**environment, "ASYNX_CONFIG_PATH": str(root / "missing.json")},
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)["error"]["details"]["next_action_args"], ["login"])
