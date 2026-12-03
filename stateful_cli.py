# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise Flatpak's public CLI with generated sequences on disposable installations."""

import argparse
import json
import os
import re
import shutil
import stat
import sys
import unittest
from collections import Counter
from collections.abc import Generator
from configparser import ConfigParser
from configparser import Error as ConfigError
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from types import TracebackType
from typing import TYPE_CHECKING

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.database import DirectoryBasedExampleDatabase
from hypothesis.internal.compat import ExceptionGroup
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from fixture_manifest import FixtureManifest, load_fixture
from run import (
    INVALID_TARGET_PATH,
    DiagnosticFailure,
    PrerequisiteError,
    environment,
    execute,
    session_bus,
)
from target_config import REFERENCE_BUILD_ENV, TargetConfig, load_target, parse_environment

if TYPE_CHECKING:
    from unittest.runner import _TextTestStream

    TextResult = unittest.TextTestResult[_TextTestStream]
else:
    TextResult = unittest.TextTestResult

TARGET = TargetConfig("reference", "/usr/bin/flatpak", (), {}, {})
ADAPTER = Path(__file__).with_name("flatpak-adapter.py").resolve()
NAMES = st.sampled_from(("alpha", "beta", "gamma"))
REPO_NAMES = ("one", "two")
counts: Counter[str] = Counter()


class FixtureSetupError(BaseException):
    """Abort generation without shrinking an infrastructure error; unittest reports an error."""


class TargetMismatch(AssertionError):
    """A completed observation disagrees with the stateful model."""


@contextmanager
def fixture_setup() -> Generator[None, None, None]:
    try:
        yield
    except Exception as error:
        raise FixtureSetupError(f"stateful fixture setup failed: {error}") from error


@cache
def command_failure(operation: tuple[str, ...], *,
                    interrupted: bool = False) -> type[AssertionError]:
    # Hypothesis keys on exception type and raise site. Keep CLI modes distinct,
    # but let generated values, ref names and temporary paths shrink together.
    base = AssertionError if interrupted else TargetMismatch
    return type("Failed_" + "_".join(operation), (base,), {})


@contextmanager
def isolated_installation() -> Generator[tuple[Path, dict[str, str]], None, None]:
    with TemporaryDirectory() as temp:
        root = Path(temp).resolve()
        env = environment(root, TARGET)
        adapter = execute([sys.executable, str(ADAPTER), str(root)], env, root, [], timeout=15)
        adapter.check_returncode()
        env.update(parse_environment(json.loads(adapter.stdout)))
        with session_bus(env, root):
            yield root, env


class IsolatedMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.installation = isolated_installation()
        with fixture_setup():
            self.root, self.env = self.installation.__enter__()
        counts[f"{type(self).__name__} sequences"] += 1

    def teardown(self) -> None:
        self.installation.__exit__(None, None, None)

    def command(self, *argv: str) -> str:
        operation = (argv[1], *(arg.partition("=")[0] if arg.startswith("-") else "ARG"
                                for arg in argv[2:]))
        try:
            result = execute(list(argv), self.env, self.root, [], timeout=15)
        except DiagnosticFailure as error:
            raise command_failure(operation, interrupted=True)(str(error)) from error
        except (PrerequisiteError, OSError) as error:
            raise FixtureSetupError(f"cannot execute {argv[0]}: {error}") from error
        if result.returncode:
            if re.search(r"min-free-space-(?:percent '\d+%'|size \d+MB) would be exceeded",
                         result.stderr):
                raise FixtureSetupError(f"installation free-space reserve: {result.stderr}")
            space = os.statvfs(self.root)
            if space.f_bavail == 0 or (space.f_files and space.f_favail == 0):
                raise FixtureSetupError(f"installation filesystem exhausted: {result.stderr}")
            raise command_failure(operation)(f"{argv} exited {result.returncode}: {result.stderr}")
        return result.stdout

    def cli(self, command: str, *args: str) -> str:
        return self.command(TARGET.cli, command, "--user", *args).strip()


@contextmanager
def empty_repository() -> Generator[Path, None, None]:
    with isolated_installation() as (root, env):
        repo = root / "empty"
        for argv in (["ostree", f"--repo={repo}", "init", "--mode=archive"],
                     [TARGET.cli, "build-update-repo", str(repo)]):
            result = execute(argv, env, root, [], timeout=15)
            if result.returncode:
                raise FixtureSetupError(f"cannot prepare empty repository: {argv}: {result.stderr}")
        yield repo


class Remotes(IsolatedMachine):
    def __init__(self, empty_repo: Path) -> None:
        super().__init__()
        self.empty_repo = empty_repo
        self.expected: dict[str, str] = {}

    @initialize()
    def create_repos(self) -> None:
        with fixture_setup():
            for name in REPO_NAMES:
                shutil.copytree(self.empty_repo, self.root / name)

    @rule(name=NAMES, repo=st.sampled_from(REPO_NAMES))
    def add(self, name: str, repo: str) -> None:
        url = (self.root / repo).as_uri()
        self.cli("remote-add", "--if-not-exists", "--no-gpg-verify", name, url)
        counts["duplicate add" if name in self.expected else "new add"] += 1
        self.expected.setdefault(name, url)

    @precondition(lambda self: bool(self.expected))
    @rule(data=st.data(), repo=st.sampled_from(REPO_NAMES))
    def retarget(self, data: st.DataObject, repo: str) -> None:
        name = data.draw(st.sampled_from(sorted(self.expected)), label="existing remote")
        url = (self.root / repo).as_uri()
        self.cli("remote-modify", f"--url={url}", name)
        self.expected[name] = url
        counts["retarget"] += 1

    @precondition(lambda self: bool(self.expected))
    @rule(data=st.data())
    def delete(self, data: st.DataObject) -> None:
        name = data.draw(st.sampled_from(sorted(self.expected)), label="existing remote")
        self.cli("remote-delete", name)
        del self.expected[name]
        counts["delete"] += 1

    @invariant()
    def listing_matches_model(self) -> None:
        listing = self.command(TARGET.cli, "remotes", "--user", "--columns=name,url")
        rows = listing.rstrip("\n").splitlines()
        expected = sorted(f"{name}\t{url}" for name, url in self.expected.items())
        if sorted(rows) != expected:
            raise TargetMismatch((rows, expected))
        counts["listing checks"] += 1


APPS = ("org.example.First", "org.example.Second")
KEYS = ("languages", "extra-languages")


class OverrideParser(ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        return optionstr  # Environment variable names are case-sensitive.


class Policy(IsolatedMachine):
    @initialize()
    def baseline(self) -> None:
        with fixture_setup():
            self.defaults = {key: self.cli("config", "--get", key) for key in KEYS}
        self.config = self.defaults.copy()
        self.patterns: dict[str, set[str]] = {"mask": set(), "pin": set()}
        self.overrides: dict[str, dict[str, str]] = {app: {} for app in APPS}

    @rule(key=st.sampled_from(KEYS), value=st.sampled_from(("de", "fr", "ja", None)))
    def configure(self, key: str, value: str | None) -> None:
        if value is None:
            self.cli("config", "--unset", key)
            self.config[key] = self.defaults[key]
        else:
            self.cli("config", "--set", key, value)
            self.config[key] = value
        counts["configure"] += 1

    @rule(command=st.sampled_from(("mask", "pin")), app=st.sampled_from(APPS))
    def toggle_pattern(self, command: str, app: str) -> None:
        pattern = f"runtime/{app}/*/stable"
        patterns = self.patterns[command]
        if pattern in patterns:
            self.cli(command, "--remove", pattern)
            patterns.remove(pattern)
        else:
            self.cli(command, pattern)
            patterns.add(pattern)
        counts[command] += 1

    @rule(app=st.sampled_from(APPS), key=st.sampled_from(("FIRST", "SECOND")),
          value=st.sampled_from(("one", "two", None)))
    def override(self, app: str, key: str, value: str | None) -> None:
        if value is None:
            self.cli("override", "--reset", app)
            self.overrides[app].clear()
        else:
            self.cli("override", f"--env={key}={value}", app)
            self.overrides[app][key] = value
        counts["override"] += 1

    @invariant()
    def policy_matches(self) -> None:
        for key, value in self.config.items():
            actual = self.cli("config", "--get", key)
            if actual != value:
                raise TargetMismatch((key, actual, value))
        for command, patterns in self.patterns.items():
            listed = [row.strip() for row in self.cli(command).splitlines()]
            if sorted(listed) != sorted(patterns):
                raise TargetMismatch((command, listed, patterns))
        for app, env in self.overrides.items():
            parser = OverrideParser(interpolation=None)
            try:
                parser.read_string(self.cli("override", "--show", app))
            except ConfigError as error:
                raise TargetMismatch(f"invalid override for {app}: {error}") from error
            values = dict(parser.items("Environment")) if parser.has_section("Environment") else {}
            if values != env:
                raise TargetMismatch((app, values, env))
        counts["policy checks"] += 1


class Lifecycle(IsolatedMachine):
    def __init__(self, directory: Path, fixture: FixtureManifest) -> None:
        super().__init__()
        self.directory = directory
        self.fixture = fixture
        self.app = f"app/{fixture['app']}/{fixture['arch']}/{fixture['branch']}"
        self.runtime = f"runtime/{fixture['runtime']}/{fixture['arch']}/{fixture['branch']}"
        self.published = "A"
        self.installed: str | None = None
        self.has_runtime = False
        self.masked = False
        self.pinned = False

    @initialize()
    def add_origin(self) -> None:
        with fixture_setup():
            self.cli("remote-add", "--no-gpg-verify", "origin", (self.directory / "A").as_uri())

    @precondition(lambda self: self.published == "A")
    @rule()
    def publish(self) -> None:
        self.cli("remote-modify", f"--url={(self.directory / 'B').as_uri()}", "origin")
        self.published = "B"
        counts["publish"] += 1

    @precondition(lambda self: self.installed is None and not self.masked)
    @rule()
    def install(self) -> None:
        self.cli("install", "-y", "origin", self.app)
        self.installed = self.published
        self.has_runtime = True
        counts["install"] += 1

    @precondition(lambda self: self.installed is not None)
    @rule()
    def update(self) -> None:
        self.cli("update", "-y")
        if self.masked:
            counts["masked update"] += 1
        else:
            counts["upgrade" if self.installed != self.published else "current update"] += 1
            self.installed = self.published

    @rule()
    def toggle_mask(self) -> None:
        self.cli("mask", *(["--remove"] if self.masked else []), self.app)
        self.masked = not self.masked

    @rule()
    def toggle_pin(self) -> None:
        self.cli("pin", *(["--remove"] if self.pinned else []), self.runtime)
        self.pinned = not self.pinned

    @precondition(lambda self: self.installed is not None)
    @rule()
    def uninstall(self) -> None:
        self.cli("uninstall", "-y", self.app)
        self.installed = None
        counts["uninstall"] += 1

    @precondition(lambda self: self.has_runtime)
    @rule()
    def prune(self) -> None:
        self.cli("uninstall", "-y", "--unused")
        self.has_runtime = self.pinned or self.installed is not None
        counts["prune"] += 1

    @invariant()
    def refs_match(self) -> None:
        masked = self.cli("mask")
        if masked != (self.app if self.masked else ""):
            raise TargetMismatch(("mask", masked, self.masked))
        pinned = self.cli("pin")
        if pinned != (self.runtime if self.pinned else ""):
            raise TargetMismatch(("pin", pinned, self.pinned))
        expected = []
        if self.installed is not None:
            expected.append(self.app)
            commit = self.cli("info", "--show-commit", self.app)
            expected_commit = self.fixture["commits"][self.installed]
            if commit != expected_commit:
                raise TargetMismatch((self.app, commit, expected_commit))
        if self.has_runtime:
            expected.append(self.runtime)
            commit = self.cli("info", "--show-commit", self.runtime)
            expected_commit = self.fixture["runtime_commit"]
            if commit != expected_commit:
                raise TargetMismatch((self.runtime, commit, expected_commit))
        # The ref column omits the app/ or runtime/ prefix.
        refs = sorted(self.cli("list", "--all", "--columns=ref").splitlines())
        expected_refs = sorted(ref.split("/", 1)[1] for ref in expected)
        if refs != expected_refs:
            raise TargetMismatch((refs, expected_refs))
        commit = self.cli("remote-info", "--show-commit", "origin", self.app)
        expected_commit = self.fixture["commits"][self.published]
        if commit != expected_commit:
            raise TargetMismatch(("origin", commit, expected_commit))
        counts["lifecycle checks"] += 1


campaign = settings(
    max_examples=30, stateful_step_count=12, deadline=None, print_blob=True,
    derandomize=False, database=DirectoryBasedExampleDatabase(".hypothesis/examples"),
)
TestPolicy = Policy.TestCase
TestPolicy.settings = campaign


class Publication(IsolatedMachine):
    """A staged branch is invisible until published; a bundle snapshots one published ref."""

    def __init__(self, directory: Path, fixture: FixtureManifest, empty_repo: Path) -> None:
        super().__init__()
        self.empty_repo = empty_repo
        self.directory = directory
        self.fixture = fixture
        self.tree = self.root / "tree"
        self.repo = self.root / "publisher"
        self.mirror = self.root / "mirror"
        self.name = "org.example.Publish"
        self.created = False
        self.entrypoint: str | None = None
        self.staged: set[str] = set()
        self.visible: set[str] = set()
        self.snapshot_ref_commit: tuple[str, str] | None = None
        self.imported: dict[str, str] = {}

    def ref(self, branch: str) -> str:
        return f"app/{self.name}/{self.fixture['arch']}/{branch}"

    @initialize()
    def initialize_publication(self) -> None:
        self.repositories()
        self.publication_matches()
        self.create_tree()

    def repositories(self) -> None:
        with fixture_setup():
            self.cli("remote-add", "--no-gpg-verify", "fixture", (self.directory / "A").as_uri())
            runtime = self.fixture["runtime"]
            self.cli("install", "-y", "fixture",
                     f"runtime/{runtime}/{self.fixture['arch']}/{self.fixture['branch']}")
            for repo in (self.repo, self.mirror):
                shutil.copytree(self.empty_repo, repo)
                self.cli("remote-add", "--no-gpg-verify", repo.name, repo.as_uri())

    def create_tree(self) -> None:
        runtime = self.fixture["runtime"]
        self.command(TARGET.cli, "build-init", str(self.tree), self.name, runtime, runtime,
                     self.fixture["branch"])
        self.created = True

    @precondition(lambda self: self.created and self.entrypoint is None)
    @rule(entrypoint=st.sampled_from(("probe", "viewer")))
    def finish(self, entrypoint: str) -> None:
        binary = self.tree / "files/bin" / entrypoint
        with fixture_setup():
            binary.parent.mkdir()
            shutil.copy2(self.directory / "assets/app-tree/files/bin/blackbox-probe", binary)
        self.command(TARGET.cli, "build-finish", f"--command={entrypoint}", str(self.tree))
        self.entrypoint = entrypoint

    @precondition(lambda self: self.entrypoint is not None and "test" not in self.staged)
    @rule()
    def export(self) -> None:
        self.command(TARGET.cli, "build-export", "--disable-sandbox", "--no-update-summary",
                     str(self.repo), str(self.tree), "test")
        self.staged.add("test")

    @precondition(lambda self: "test" in self.staged and "stable" not in self.staged)
    @rule()
    def promote(self) -> None:
        self.command(TARGET.cli, "build-commit-from", f"--src-ref={self.ref('test')}",
                     "--no-update-summary", str(self.repo), self.ref("stable"))
        self.staged.add("stable")

    @precondition(lambda self: self.staged != self.visible)
    @rule()
    def publish(self) -> None:
        self.command(TARGET.cli, "build-update-repo", str(self.repo))
        self.visible = self.staged.copy()

    @precondition(lambda self: bool(self.visible))
    @rule(prefer_stable=st.booleans())
    def snapshot(self, prefer_stable: bool) -> None:
        branch = "stable" if prefer_stable and "stable" in self.visible else "test"
        ref = self.ref(branch)
        commit = self.cli("remote-info", "--show-commit", "publisher", ref)
        self.command(TARGET.cli, "build-bundle", str(self.repo), str(self.root / "app.flatpak"),
                     self.name, branch)
        self.snapshot_ref_commit = ref, commit

    @precondition(lambda self: self.snapshot_ref_commit is not None)
    @rule()
    def import_bundle(self) -> None:
        assert self.snapshot_ref_commit is not None
        self.command(TARGET.cli, "build-import-bundle", str(self.mirror),
                     str(self.root / "app.flatpak"))
        ref, commit = self.snapshot_ref_commit
        self.imported[ref] = commit

    @invariant()
    def publication_matches(self) -> None:
        if self.created:
            parser = ConfigParser(interpolation=None)
            try:
                if not stat.S_ISDIR((self.tree / "files").stat().st_mode):
                    raise TargetMismatch(f"not a directory: {self.tree / 'files'}")
                data = (self.tree / "metadata").read_text()
                parser.read_string(data)
            except (UnicodeDecodeError, ConfigError) as error:
                raise TargetMismatch(f"invalid application metadata: {error}") from error
            except OSError as error:
                if error.errno not in INVALID_TARGET_PATH:
                    raise
                raise TargetMismatch(f"invalid application tree: {error}") from error
            name = parser.get("Application", "name", fallback=None)
            if name != self.name:
                raise TargetMismatch(("name", name, self.name))
            runtime = f"{self.fixture['runtime']}/{self.fixture['arch']}/{self.fixture['branch']}"
            actual_runtime = parser.get("Application", "runtime", fallback=None)
            if actual_runtime != runtime:
                raise TargetMismatch(("runtime", actual_runtime, runtime))
            if self.entrypoint is not None:
                command = parser.get("Application", "command", fallback=None)
                if command != self.entrypoint:
                    raise TargetMismatch(("command", command, self.entrypoint))
        for repo, refs in ((self.repo, {self.ref(b) for b in self.visible}),
                           (self.mirror, set(self.imported))):
            listing = self.cli("remote-ls", "--app", "--all", "--columns=ref", repo.name)
            if set(listing.splitlines()) != refs:
                raise TargetMismatch((repo.name, listing, refs))
            for ref in refs:
                metadata = self.command(TARGET.cli, "repo", f"--metadata={ref}", str(repo))
                parser = ConfigParser(interpolation=None)
                try:
                    parser.read_string(metadata)
                except ConfigError as error:
                    raise TargetMismatch(f"invalid repo metadata for {ref}: {error}") from error
                command = parser.get("Application", "command", fallback=None)
                if command != self.entrypoint:
                    raise TargetMismatch((repo.name, ref, command, self.entrypoint))
        for ref, commit in self.imported.items():
            actual = self.cli("remote-info", "--show-commit", "mirror", ref)
            if actual != commit:
                raise TargetMismatch((ref, actual, commit))
        counts["publication checks"] += 1


class FixtureCase(unittest.TestCase):
    fixtures: Path
    manifest: FixtureManifest

    @classmethod
    def setUpClass(cls) -> None:
        installation = isolated_installation()
        root, env = installation.__enter__()
        cls.addClassCleanup(installation.__exit__, None, None, None)
        cls.fixtures = root / "fixtures"
        prepare = Path(__file__).with_name("prepare.py").resolve()
        result = execute([sys.executable, str(prepare), "--basic", "--flatpak", TARGET.cli,
                          str(cls.fixtures)], env, root, [], timeout=120)
        if result.returncode:
            raise RuntimeError(f"fixture preparation failed: {result.stderr}")
        cls.manifest = load_fixture(cls.fixtures / "fixture.json")


class TestRemotes(unittest.TestCase):
    def test_remotes(self) -> None:
        with empty_repository() as repo:
            run_state_machine_as_test(  # type: ignore[no-untyped-call]
                lambda: Remotes(repo), settings=campaign)


class TestPublication(FixtureCase):
    def setUp(self) -> None:
        repository = empty_repository()
        self.empty_repo = repository.__enter__()
        self.addCleanup(repository.__exit__, None, None, None)

    def test_publication(self) -> None:
        run_state_machine_as_test(  # type: ignore[no-untyped-call]
            lambda: Publication(self.fixtures, self.manifest, self.empty_repo), settings=campaign)

    def test_promote_and_mirror(self) -> None:
        machine = Publication(self.fixtures, self.manifest, self.empty_repo)
        self.addCleanup(machine.teardown)
        machine.repositories()
        machine.create_tree()
        machine.finish("probe")
        machine.export()
        machine.publication_matches()
        machine.publish()
        machine.snapshot(False)
        machine.promote()
        machine.publication_matches()
        machine.publish()
        machine.import_bundle()
        machine.publication_matches()
        machine.snapshot(True)
        machine.import_bundle()
        machine.publication_matches()


class TestLifecycle(FixtureCase):
    def test_revisions(self) -> None:
        run_state_machine_as_test(  # type: ignore[no-untyped-call]
            lambda: Lifecycle(self.fixtures, self.manifest), settings=campaign)

    def test_masked_update_and_pinned_cleanup(self) -> None:
        machine = Lifecycle(self.fixtures, self.manifest)
        self.addCleanup(machine.teardown)
        for action in (machine.add_origin, machine.install, machine.toggle_mask, machine.publish,
                       machine.update, machine.toggle_mask, machine.update, machine.toggle_pin,
                       machine.uninstall, machine.prune, machine.toggle_pin, machine.prune):
            with self.subTest(action=action.__name__):
                action()
                machine.refs_match()

def target_mismatches_only(error: BaseException | None) -> bool:
    if type(error) is ExceptionGroup:
        children: tuple[BaseException, ...] = getattr(error, "exceptions", ())
        return bool(children) and all(target_mismatches_only(child) for child in children)
    return isinstance(error, TargetMismatch)


ExcInfo = tuple[type[BaseException], BaseException, TracebackType] | tuple[None, None, None]


class CampaignResult(TextResult):
    def addError(self, test: unittest.TestCase, err: ExcInfo) -> None:
        if target_mismatches_only(err[1]):
            super().addFailure(test, err)
        else:
            super().addError(test, err)

    addFailure = addError

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase,
                   err: ExcInfo | None) -> None:
        if err is not None:
            self.addError(subtest, err)
        else:
            super().addSubTest(test, subtest, err)


class CampaignRunner(unittest.TextTestRunner):
    resultclass = CampaignResult


def campaign_complete(result: unittest.TestResult) -> bool:
    return bool(result.testsRun and not (
        result.shouldStop or result.errors or result.skipped or result.expectedFailures
        or result.unexpectedSuccesses
    ))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--allow-expected-failures", action="store_true")
    args, unittest_args = parser.parse_known_args()
    if args.target:
        reference = load_target(args.target)
        if not (len(reference.adapter) == 2 and reference.adapter[0] == "python3"
                and (args.target.parent / reference.adapter[1]).resolve() == ADAPTER):
            parser.error("--target requires the reference adapter: python3 flatpak-adapter.py")
        # Only import build paths. The reference adapter owns all installation paths.
        TARGET = TargetConfig(reference.name, reference.cli, (), {
            key: value for key, value in reference.environment.items() if key in REFERENCE_BUILD_ENV
        }, {})
    print(f"Stateful target: {TARGET.name} ({TARGET.cli})", flush=True)
    try:
        if args.allow_expected_failures:
            result = unittest.main(argv=[sys.argv[0], *unittest_args], testRunner=CampaignRunner,
                                   exit=False).result
            if (result.failures or result.errors) and (output := os.environ.get("GITHUB_OUTPUT")):
                with Path(output).open("a") as stream:
                    stream.write("save_examples=true\n")
            sys.exit(0 if campaign_complete(result) else 1)
        unittest.main(argv=[sys.argv[0], *unittest_args])
    finally:
        print(dict(counts))
