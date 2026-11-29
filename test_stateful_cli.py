# SPDX-License-Identifier: LGPL-2.1-or-later
"""Regression checks for classification of failures in generated CLI sequences."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings
from hypothesis import strategies as st

from stateful_cli import FixtureSetupError, Remotes


class StatefulFailureTests(unittest.TestCase):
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
