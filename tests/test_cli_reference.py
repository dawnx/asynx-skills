"""Keep published help usable without credentials, a server or an exporting terminal."""
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch


class CLIReferenceTests(unittest.TestCase):
    def test_export_is_offline_deterministic_and_includes_nested_commands(self):
        path = Path(__file__).resolve().parents[1] / "scripts/export-cli-reference.py"
        spec = importlib.util.spec_from_file_location("export_cli_reference", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch("asxlib.config.read_config", side_effect=AssertionError("must not read user config")), \
             patch("socket.create_connection", side_effect=AssertionError("must not connect")):
            with patch.dict(os.environ, {"COLUMNS": "40"}):
                first = module.export()
            with patch.dict(os.environ, {"COLUMNS": "200"}):
                self.assertEqual(first, module.export())
        commands = {tuple(item["path"]): item["help"] for item in first["commands"]}
        self.assertEqual(len(commands), len(first["commands"]))
        for name in [("login",), ("edit",), ("video", "generate"), ("model", "rig"),
                     ("task", "recover"), ("batch", "status"), ("image", "contact-sheet")]:
            self.assertIn(name, commands)
            self.assertIn("--help", commands[name])
        self.assertIn("--max-wait", commands[("video", "generate")])
        self.assertIn("--source", commands[("model", "rig")])
        self.assertIn("--refresh", commands[("batch", "status")])
