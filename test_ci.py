# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise the CI namespace probe with real bubblewrap."""

import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch


class CompatibilityProbeTests(unittest.TestCase):
    def test_multiuser_preflight_requires_writer_access_to_commit_contents(self) -> None:
        helper = importlib.import_module("ci.system_helper")
        repository = Path("/fixtures/B")
        ref = "app/org.example.App/x86_64/test"
        commit = "a" * 64
        prefix = ["runuser", "--user", helper.WRITER, "--"]

        def verify_as_writer(argv: list[str]) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:len(prefix)], prefix)
            if "remote-add" in argv or "remote-info" in argv:
                return subprocess.CompletedProcess(argv, 0, commit, "")
            self.assertIn("checkout", argv)
            raise RuntimeError("permission denied reading commit contents")

        with (
            patch.object(helper, "command", side_effect=verify_as_writer),
            self.assertRaisesRegex(RuntimeError, "permission denied"),
        ):
            helper.verify_fixture_ref(repository, ref, commit, Path("/home/writer"))

        def unreadable_summary(argv: list[str]) -> subprocess.CompletedProcess[str]:
            self.assertEqual(argv[:len(prefix)], prefix)
            if "remote-info" in argv:
                raise RuntimeError("permission denied reading summary")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch.object(helper, "command", side_effect=unreadable_summary),
            self.assertRaisesRegex(RuntimeError, "reading summary"),
        ):
            helper.verify_fixture_ref(repository, ref, commit, Path("/home/writer"))

    def test_multiuser_command_preserves_mismatch_with_non_text_diagnostics(self) -> None:
        command = importlib.import_module("ci.system_helper").command

        with redirect_stdout(StringIO()):
            result = command([sys.executable, "-c", "import os; os.write(2, b'\\xff'); "
                              "raise SystemExit(os.EX_DATAERR)"], success=False)
        self.assertEqual(result.returncode, os.EX_DATAERR)
        self.assertEqual(result.stderr, "\ufffd")

    def test_build_disables_docs_for_old_and_new_meson_options(self) -> None:
        if os.getuid() == 0:
            self.skipTest("CI helper requires an ordinary user")
        suite = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory(prefix="ci-api-docs-") as temporary:
            root = Path(temporary)
            (root / "logs").mkdir()
            (root / "source").mkdir()
            tools = root / "tools"
            tools.mkdir()
            commit = "a" * 40
            git = tools / "git"
            git.write_text(f"#!/bin/sh\nprintf '%s\\n' '{commit}'\n")
            git.chmod(0o755)
            meson = tools / "meson"
            meson.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$MESON_ARGS\"\nexit 23\n")
            meson.chmod(0o755)
            recorded = root / "meson-args"
            env = {**os.environ, "BB_CI_ROOT": str(root), "TMPDIR": str(root),
                   "FLATPAK_REFERENCE_COMMIT": commit, "MESON_ARGS": str(recorded),
                   "PATH": f"{tools}{os.pathsep}{os.defpath}"}
            for option in ("gtkdoc", "api_docs"):
                (root / "source/meson_options.txt").write_text(
                    f"option(\n  '{option}',\n  type : 'feature',\n)\n")
                result = subprocess.run(
                    ["bash", str(suite / "ci/compatibility.sh"), "build"],
                    cwd=suite, env=env, text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 23, result.stderr)
                arguments = recorded.read_text().splitlines()
                self.assertIn(f"-D{option}=disabled", arguments)
                other = "api_docs" if option == "gtkdoc" else "gtkdoc"
                self.assertNotIn(f"-D{other}=disabled", arguments)

    def test_checkout_resolves_tag_types_and_branch_and_rejects_wrong_pins(self) -> None:
        if os.getuid() == 0:
            self.skipTest("CI helper requires an ordinary user")
        suite = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory(prefix="ci-checkout-") as temporary:
            root = Path(temporary)
            remote = root / "remote"
            env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_COMMITTER_NAME": "Test",
                   "GIT_AUTHOR_EMAIL": "test@example.org",
                   "GIT_COMMITTER_EMAIL": "test@example.org"}

            def git(*args: str) -> str:
                return subprocess.check_output(
                    ["git", "-C", str(remote), *args], env=env, text=True).strip()

            subprocess.run(["git", "init", "-b", "main", str(remote)],
                           env=env, check=True, capture_output=True)
            git("commit", "--allow-empty", "-m", "First")
            first = git("rev-parse", "HEAD")
            git("tag", "lightweight")
            git("tag", "-a", "annotated", "-m", "Release")
            git("commit", "--allow-empty", "-m", "Second")
            second = git("rev-parse", "HEAD")
            for index, (ref, pin, expected) in enumerate([
                ("refs/tags/lightweight", first, first),
                ("refs/tags/annotated", first, first),
                ("refs/heads/main", "", second),
                ("refs/tags/annotated", second, None),
                ("refs/tags/missing", first, None),
                (first, first, None),
            ]):
                with self.subTest(ref=ref, pin=pin):
                    work = root / str(index)
                    (work / "logs").mkdir(parents=True)
                    output = work / "environment"
                    checkout_env = {
                        **env, "BB_CI_ROOT": str(work), "TMPDIR": str(root),
                        "FLATPAK_BASELINE_REF": ref,
                        "GITHUB_ENV": str(output), "GIT_CONFIG_COUNT": "1",
                        "GIT_CONFIG_KEY_0": f"url.{remote.as_uri()}.insteadOf",
                        "GIT_CONFIG_VALUE_0": "https://github.com/flatpak/flatpak.git",
                    }
                    if pin:
                        checkout_env["FLATPAK_REFERENCE_COMMIT"] = pin
                    result = subprocess.run(
                        ["bash", str(suite / "ci/compatibility.sh"), "checkout"],
                        cwd=suite, env=checkout_env, capture_output=True, text=True,
                        timeout=30, check=False)
                    if expected is None:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(output.exists())
                    else:
                        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                        self.assertEqual(output.read_text(),
                                         f"FLATPAK_REFERENCE_COMMIT={expected}\n")
                        self.assertEqual((work / "logs/reference-commit.txt").read_text(),
                                         expected + "\n")
                        actual = subprocess.check_output(
                            ["git", "-C", str(work / "source"), "rev-parse", "HEAD"],
                            text=True).strip()
                        self.assertEqual(actual, expected)

    def test_system_helper_provisioning_rejects_an_unprovisioned_host(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci-system-guard-") as temporary:
            root = Path(temporary)
            (root / "logs").mkdir()
            suite = Path(__file__).resolve().parent
            env = {key: value for key, value in os.environ.items()
                   if key not in ("GITHUB_ACTIONS", "RUNNER_ENVIRONMENT")}
            for phase in ("start", "probe", "stop", "case"):
                result = subprocess.run(
                    [sys.executable, str(suite / "ci/system_helper.py"), phase, str(root)],
                    env=env, text=True, capture_output=True, timeout=10, check=False)
                self.assertEqual(result.returncode, 2)
                self.assertIn("requires root in a disposable", result.stderr)
                self.assertEqual(list(root.iterdir()), [root / "logs"])

    def test_logged_runner_failure_remains_fatal_and_gets_fallback(self) -> None:
        if os.getuid() == 0:
            self.skipTest("CI helper requires an ordinary user")
        with tempfile.TemporaryDirectory(prefix="ci-failure-") as temporary:
            root = Path(temporary)
            (root / "logs").mkdir()
            uv = root / "uv"
            uv.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" > \"$UV_ARGS\"\n"
                          "printf 'controlled runner failure\\n'\nexit 23\n")
            uv.chmod(0o755)
            suite = Path(__file__).resolve().parent
            summary = root / "summary.md"
            env = {**os.environ, "BB_CI_ROOT": str(root), "TMPDIR": str(root),
                    "FLATPAK_REFERENCE_COMMIT": "0" * 40,
                    "PATH": f"{root}{os.pathsep}{os.defpath}",
                    "UV_ARGS": str(root / "uv-args"),
                    "GITHUB_STEP_SUMMARY": str(summary)}
            command = ["bash", str(suite / "ci/compatibility.sh"), "run",
                       "--allow-expected-failures"]
            result = subprocess.run(command, cwd=suite, env=env, capture_output=True,
                                    text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 23)
            self.assertIn("--allow-expected-failures", (root / "uv-args").read_text())
            self.assertIn("controlled runner failure", (root / "logs/run.log").read_text())
            result = subprocess.run(["bash", str(suite / "ci/compatibility.sh"), "summary"],
                                    cwd=suite, env=env, capture_output=True,
                                    text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Coverage and timings are unverified", summary.read_text())

    def test_fallback_summary_without_run_and_without_duplicate_delivery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ci-summary-") as temporary:
            root = Path(temporary)
            summary = root / "summary.md"
            summary.write_text("earlier step")
            suite = Path(__file__).resolve().parent
            env = {**os.environ, "BB_CI_ROOT": str(root / "not-initialized"),
                   "GITHUB_STEP_SUMMARY": str(summary)}
            command = ["bash", str(suite / "ci/compatibility.sh"), "summary"]
            result = subprocess.run(command, cwd=suite, env=env, capture_output=True,
                                    text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(summary.read_text().startswith("earlier step\n\n## Flatpak"))
            self.assertIn("No completed report summary", summary.read_text())
            self.assertNotIn("0%", summary.read_text())
            self.assertNotIn("\x1b", summary.read_text())
            delivered = root / "not-initialized/results/job-summary.md"
            delivered.parent.mkdir(parents=True)
            # A report alone does not prove delivery to Actions succeeded.
            delivered.with_name("report.json").write_text('{"complete": true}')
            summary.write_text("")
            result = subprocess.run(command, cwd=suite, env=env, capture_output=True,
                                    text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("No completed report summary", summary.read_text())
            delivered.write_text("## Flatpak compatibility\n\nUNSUCCESSFUL\n")
            # GITHUB_STEP_SUMMARY changes between steps. Only the marker is shared.
            env["GITHUB_STEP_SUMMARY"] = str(root / "new-step-summary.md")
            result = subprocess.run(command, cwd=suite, env=env, capture_output=True,
                                    text=True, timeout=10, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(Path(env["GITHUB_STEP_SUMMARY"]).exists())

    def test_nested_root_namespace_probe(self) -> None:
        bwrap = shutil.which("bwrap")
        if bwrap is None or os.getuid() == 0:
            self.skipTest("requires bubblewrap and an ordinary user")
        outer = subprocess.run([
            bwrap, "--unshare-all", "--ro-bind", "/", "/", "--proc", "/proc",
            "--dev", "/dev", "--uid", "0", "--gid", "0", "/usr/bin/true",
        ], capture_output=True, text=True, timeout=15, check=False)
        if outer.returncode:
            self.skipTest(f"unprivileged namespaces unavailable: {outer.stderr.strip()}")

        with tempfile.TemporaryDirectory(prefix="ci-probe-") as temporary:
            root = Path(temporary)
            (root / "logs").mkdir()
            helper = root / "build/subprojects/bubblewrap/flatpak-bwrap"
            helper.parent.mkdir(parents=True)
            helper.symlink_to(bwrap)
            suite = Path(__file__).resolve().parent
            result = subprocess.run([
                "bash", str(suite / "ci/compatibility.sh"), "probe",
            ], cwd=suite, env={
                **os.environ, "BB_CI_ROOT": str(root), "TMPDIR": str(root),
                "FLATPAK_REFERENCE_COMMIT": "0" * 40,
            }, capture_output=True, text=True, timeout=30, check=False)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
