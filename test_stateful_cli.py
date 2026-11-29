# SPDX-License-Identifier: LGPL-2.1-or-later
"""Regression checks for classification of failures in generated CLI sequences."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings
from hypothesis import strategies as st

from fixture_manifest import FixtureManifest
from stateful_cli import FixtureSetupError, Publication, Remotes


class StatefulFailureTests(unittest.TestCase):
    def test_custom_adapter_is_rejected_before_testing(self) -> None:
        with TemporaryDirectory() as root:
            target = Path(root) / "target.json"
            target.write_text(json.dumps({"name": "custom", "cli": "/missing/flatpak",
                                          "adapter": ["python3", "custom-adapter.py"]}))
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("stateful_cli.py")),
                 "--target", str(target)], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("--target requires the reference adapter", result.stderr)

    def test_missing_publication_input_is_a_setup_error(self) -> None:
        fixture: FixtureManifest = {
            "schema": 1, "arch": "x86_64", "app": "org.example.App", "runtime": "org.example.Sdk",
            "branch": "test", "commits": {}, "runtime_commit": "", "sha256": {},
        }
        with TemporaryDirectory() as root:
            machine = Publication(Path(root), fixture, Path(root))
            self.addCleanup(machine.teardown)
            (machine.tree / "files").mkdir(parents=True)
            with self.assertRaises(FixtureSetupError) as caught:
                machine.finish("probe")
            self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)

    def test_different_commands_report_separate_failures(self) -> None:
        with TemporaryDirectory() as root:
            machine = Remotes(Path(root))
            self.addCleanup(machine.teardown)

            @settings(database=None, deadline=None, report_multiple_bugs=True)
            @given(st.sampled_from(("install", "update")))
            def exercise(operation: str) -> None:
                machine.command("false", operation)

            with self.assertRaises(Exception) as caught:
                exercise()
            failures = getattr(caught.exception, "exceptions", ())
            self.assertCountEqual([type(error).__name__ for error in failures],
                                  ["Failed_install", "Failed_update"])

    def test_fixture_error_aborts_generation(self) -> None:
        attempts = 0
        with TemporaryDirectory() as root:
            machine = Remotes(Path(root) / "missing")
            self.addCleanup(machine.teardown)

            @settings(database=None, deadline=None)
            @given(st.integers())
            def exercise(_: int) -> None:
                nonlocal attempts
                attempts += 1
                machine.create_repos()

            with self.assertRaises(FixtureSetupError) as caught:
                exercise()
            self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)
            self.assertEqual(attempts, 1)
