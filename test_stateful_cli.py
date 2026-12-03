# SPDX-License-Identifier: LGPL-2.1-or-later
"""Regression checks for classification of failures in generated CLI sequences."""

import json
import os
import subprocess
import sys
import unittest
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.internal.compat import ExceptionGroup

from fixture_manifest import FixtureManifest
from run import DiagnosticFailure
from stateful_cli import (
    CampaignRunner,
    FixtureSetupError,
    Publication,
    Remotes,
    TargetMismatch,
    campaign_complete,
    target_mismatches_only,
)


class StatefulFailureTests(unittest.TestCase):
    def publication(self, root: Path) -> Publication:
        fixture: FixtureManifest = {
            "schema": 1, "arch": "x86_64", "app": "org.example.App", "runtime": "org.example.Sdk",
            "branch": "test", "commits": {}, "runtime_commit": "", "sha256": {},
        }
        machine = Publication(root, fixture, root)
        self.addCleanup(machine.teardown)
        (machine.tree / "files").mkdir(parents=True)
        return machine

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
        with TemporaryDirectory() as root:
            machine = self.publication(Path(root))
            with self.assertRaises(FixtureSetupError) as caught:
                machine.finish("probe")
            self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)

    def test_distinct_operations_report_separate_failures(self) -> None:
        with TemporaryDirectory() as root:
            machine = Remotes(Path(root))
            self.addCleanup(machine.teardown)

            @settings(database=None, deadline=None, report_multiple_bugs=True)
            @given(st.sampled_from(("set", "unset", "install")))
            def exercise(operation: str) -> None:
                if operation == "set":
                    machine.cli("config", "--set", "languages", "fr")
                elif operation == "unset":
                    machine.cli("config", "--unset", "languages")
                else:
                    machine.cli("install")

            failure = subprocess.CompletedProcess(["flatpak"], 1, "", "intentional test failure")
            with patch("stateful_cli.execute", return_value=failure), self.assertRaises(
                Exception
            ) as caught:
                exercise()
            failures = getattr(caught.exception, "exceptions", ())
            self.assertEqual(len({type(error) for error in failures}), 3)
            self.assertCountEqual([str(error).split(" exited")[0] for error in failures], [
                repr(("/usr/bin/flatpak", "config", "--user", "--set", "languages", "fr")),
                repr(("/usr/bin/flatpak", "config", "--user", "--unset", "languages")),
                repr(("/usr/bin/flatpak", "install", "--user")),
            ])

    def test_toggle_modes_keep_distinct_fatal_timeouts(self) -> None:
        with TemporaryDirectory() as root:
            machine = Remotes(Path(root))
            self.addCleanup(machine.teardown)
            errors = []
            with patch("stateful_cli.execute", side_effect=DiagnosticFailure("timed out")):
                for command in ("mask", "pin"):
                    for flags in ((), ("--remove",)):
                        with self.assertRaises(AssertionError) as caught:
                            machine.cli(command, *flags, "org.example.App")
                        self.assertFalse(target_mismatches_only(caught.exception))
                        errors.append(type(caught.exception))
            self.assertEqual(len(set(errors)), 4)

    def test_failed_install_on_full_filesystem_is_fatal(self) -> None:
        with TemporaryDirectory() as root:
            machine = Remotes(Path(root))
            self.addCleanup(machine.teardown)
            full = os.statvfs_result((4096, 4096, 100, 0, 0, 100, 50, 50, 0, 255))
            failed = subprocess.CompletedProcess(["flatpak"], 1, "", "No space left on device")
            with (
                patch("stateful_cli.os.statvfs", return_value=full),
                patch("stateful_cli.execute", return_value=failed),
                self.assertRaises(FixtureSetupError),
            ):
                machine.cli("install")

    def test_install_reserve_is_fatal_with_space_still_available(self) -> None:
        with TemporaryDirectory() as root:
            machine = Remotes(Path(root))
            self.addCleanup(machine.teardown)
            space = os.statvfs_result((4096, 4096, 100, 2, 2, 100, 50, 50, 0, 255))
            for reserve in ("min-free-space-percent '3%'", "min-free-space-size 500MB"):
                message = f"error: Writing content object: {reserve} would be exceeded"
                failed = subprocess.CompletedProcess(["flatpak"], 1, "", message)
                with (
                    self.subTest(reserve=reserve),
                    patch("stateful_cli.os.statvfs", return_value=space),
                    patch("stateful_cli.execute", return_value=failed),
                    self.assertRaisesRegex(FixtureSetupError, message),
                ):
                    machine.cli("install")

    def test_campaign_accepts_only_completed_assertion_failures(self) -> None:
        for error, complete in (
            (TargetMismatch(), True),
            (ExceptionGroup("observations", [TargetMismatch(), TargetMismatch()]), True),
            (ExceptionGroup("mixed", [TargetMismatch(), AssertionError()]), False),
            (FixtureSetupError(), False),
            (unittest.SkipTest("unavailable"), False),
        ):
            with self.subTest(error=error):
                def exercise(error: BaseException = error) -> None:
                    raise error

                result = CampaignRunner(stream=StringIO()).run(unittest.FunctionTestCase(exercise))
                self.assertEqual(campaign_complete(result), complete)
                self.assertEqual(bool(result.failures), complete)
        self.assertFalse(campaign_complete(unittest.TestResult()))

    def test_setup_cleanup_and_subtest_assertions_are_errors(self) -> None:
        class Cases(unittest.TestCase):
            def setUp(self) -> None:
                if self.id().endswith("test_setup"):
                    self.fail("setup")
                self.addCleanup(self.fail, "cleanup")

            def test_setup(self) -> None:
                raise RuntimeError("unreachable")

            def test_body(self) -> None:
                with self.subTest("model"):
                    raise TargetMismatch("mismatch")
                with self.subTest("harness"):
                    self.fail("harness")

        result = CampaignRunner(stream=StringIO()).run(
            unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
        self.assertFalse(campaign_complete(result))
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(len(result.errors), 3)

    def test_missing_and_malformed_publication_metadata_are_target_failures(self) -> None:
        with TemporaryDirectory() as root:
            machine = self.publication(Path(root))
            machine.created = True
            for metadata in (None, "[Application]\n", "invalid keyfile"):
                with self.subTest(metadata=metadata):
                    if metadata is not None:
                        (machine.tree / "metadata").write_text(metadata)
                    with self.assertRaises(TargetMismatch):
                        machine.publication_matches()
            metadata_path = machine.tree / "metadata"
            metadata_path.unlink()
            metadata_path.mkdir()
            with self.assertRaises(TargetMismatch):
                machine.publication_matches()
            with (
                patch.object(Path, "stat", side_effect=OSError("I/O error")),
                self.assertRaisesRegex(OSError, "I/O error"),
            ):
                machine.publication_matches()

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
