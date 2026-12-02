# SPDX-License-Identifier: LGPL-2.1-or-later
"""Observe extension data inside the app, independently of related-ref enumeration."""

from __future__ import annotations

import configparser
from pathlib import Path
from typing import TYPE_CHECKING

from cli_management_scenarios import _equal, _refs, _uninstall
from fixture_manifest import FixtureManifest

if TYPE_CHECKING:
    from run import Driver, RepositoryServer


def update_preserves_extension_selection(driver: Driver, repository: RepositoryServer, url: str,
                                         fixture: FixtureManifest, name: str) -> None:
    from run import PrerequisiteError

    queries = fixture.get("queries")
    if queries is None or "branch_follow_repo" not in queries:
        raise PrerequisiteError("reprepare query fixtures with both optional extension branches")
    repo = Path(fixture["directory"]) / queries["branch_follow_repo"]
    driver.cli_success("remote-add", "--user", "--no-gpg-verify", "plugins", repo.as_uri())
    platform, arch = fixture["runtime"], fixture["arch"]
    older_branch, selected_branch = "24.08", "25.08"
    branches = (older_branch, selected_branch)
    parents = [f"{platform}/{arch}/{branch}" for branch in branches]
    plugin_id = f"{platform}.Plugin.Example"
    plugins = [f"{plugin_id}/{arch}/{branch}" for branch in branches]
    selected_plugin = f"{plugin_id}/{arch}/{selected_branch}"
    available = driver.cli_success("remote-ls", "--user", "--all", "--columns=ref", "plugins")
    _equal(driver, set(available.splitlines()), {f"runtime/{ref}" for ref in parents + plugins},
           "both parent and optional extension branches are published")
    driver.cli_success("install", "--user", "--noninteractive", "plugins", *parents)
    driver.cli_success("install", "--user", "--noninteractive", "plugins", selected_plugin)
    expected = {*parents, selected_plugin}
    _equal(driver, _refs(driver, "--all"), expected, "only the newer plugin is selected")
    # Closed stdin leaves any proposed install unconfirmed.
    proposal = driver.cli_call("update", "--user")
    output = f"{proposal.stdout}\n{proposal.stderr}"
    proposed = any(plugin_id in line and older_branch in line for line in output.splitlines())
    driver.check(not proposed, f"update proposed the unselected plugin branch: {output.strip()}")
    driver.check(proposal.returncode == 0, f"update with nothing to do failed: {output.strip()}")
    driver.cli_success("update", "--user", "--noninteractive")
    _equal(driver, _refs(driver, "--all"), expected,
           "update must not install the older branch of the optional plugin")


def shared_cleanup(driver: Driver, repository: RepositoryServer, url: str,
                   fixture: FixtureManifest, name: str) -> None:
    from run import PrerequisiteError

    queries = fixture.get("queries")
    if queries is None or "shared_extension_repo" not in queries:
        raise PrerequisiteError("reprepare query fixtures with the shared runtime extension")
    repo = Path(fixture["directory"]) / queries["shared_extension_repo"]
    driver.cli_success("remote-add", "--user", "--no-gpg-verify", "shared", repo.as_uri())
    arch, platform = fixture["arch"], fixture["runtime"]
    first, second = (f"{app}/{arch}/test" for app in ("org.flatpak.First", "org.flatpak.Second"))
    runtime1, runtime2 = (f"{platform}/{arch}/{branch}" for branch in ("first", "second"))
    extension = f"{platform}.SharedData/{arch}/shared"
    driver.cli_success("install", "--user", "--noninteractive", "shared", first, second)
    _equal(driver, _refs(driver, "--all"), {first, second, runtime1, runtime2, extension},
           "installing only the apps brings in both runtime branches and one shared extension")

    def read_marker(app: str) -> None:
        _equal(driver, driver.cli_success("run", "--user", app, "read",
                                          "/usr/share/shared-data/marker"),
               "shared runtime extension", f"{app} can read the extension")

    read_marker(first)
    read_marker(second)
    _uninstall(driver, first)
    _uninstall(driver, "--unused")
    _equal(driver, _refs(driver, "--all"), {second, runtime2, extension},
           "cleanup removes only the unused runtime branch")
    read_marker(second)
    _uninstall(driver, second)
    _uninstall(driver, "--unused")
    _equal(driver, _refs(driver, "--all"), set(), "last consumer releases the shared extension")


def run(driver: Driver, repository: RepositoryServer, url: str,
        fixture: FixtureManifest, name: str) -> None:
    from run import PrerequisiteError

    queries = fixture.get("queries")
    if queries is None or "extension_mounts" not in queries:
        raise PrerequisiteError("independent extension mount fixtures required")
    mounts = queries["extension_mounts"]
    app, extension = mounts["app"], mounts["extension"]
    runtime = f"runtime/{fixture['runtime']}/{fixture['arch']}/{fixture['branch']}"
    if name not in {"extension-mount-same-origin", "extension-mount-remote-alias",
                    "extension-mount-separate-repos"}:
        raise ValueError(f"unknown extension mount scenario: {name}")
    separate = name == "extension-mount-separate-repos"
    origin = "queries" if name == "extension-mount-same-origin" else "extensions"
    root = Path(fixture["directory"])
    app_repo = root / mounts["app_repo" if separate else "combined_repo"]
    extension_repo = root / mounts["extension_repo"] if separate else app_repo
    commit = mounts["separate_commit" if separate else "combined_commit"]
    marker = mounts["separate_marker" if separate else "combined_marker"]
    driver.cli_success("remote-add", "--user", "--no-gpg-verify", "queries", app_repo.as_uri())
    if origin != "queries":
        driver.cli_success("remote-add", "--user", "--no-gpg-verify", origin,
                           extension_repo.as_uri())

    # Verify the independently prepared inventories, not just remote labels.
    def available(remote: str, expected: set[str]) -> None:
        refs = driver.cli_success("remote-ls", "--user", "--columns=ref", remote).splitlines()
        driver.check(len(refs) == len(expected) and set(refs) == expected,
                     f"{remote} available refs: expected {sorted(expected)}, got {refs}")

    available("queries", {app, runtime} if separate else {app, runtime, extension})
    if origin != "queries":
        available(origin, {extension} if separate else {app, runtime, extension})
    driver.cli_success("install", "--user", "--noninteractive", "queries", app)

    def state(installed: bool) -> None:
        expected = {app, runtime, extension} if installed else {app, runtime}
        refs = driver.cli_success("list", "--user", "--all", "--columns=ref").splitlines()
        short = {ref.split("/", 1)[1] for ref in expected}
        driver.check(len(refs) == len(short) and set(refs) == short,
                     f"exact installed refs: expected {sorted(short)}, got {refs}")
        driver.query(app, mounts["app_commit"])
        driver.query(runtime, mounts["runtime_commit"])
        # A live default command prevents failed sandbox startup from satisfying absence.
        output = driver.cli_success("run", "--user", app)
        driver.check(output == "A", f"default app command: expected A, got {output!r}")
        if installed:
            driver.query(extension, commit)
            actual_origin = driver.cli_success("info", "--user", "--show-origin", extension)
            driver.check(actual_origin == origin,
                         f"extension origin: expected {origin}, got {actual_origin}")
            content = driver.cli_success("run", "--user", app, "read", "/app/data/marker")
            driver.check(content == marker,
                         f"extension contents: expected {marker!r}, got {content!r}")
        else:
            missing = driver.cli_call("run", "--user", app, "read", "/app/data/marker")
            driver.check(missing.returncode == 1 and
                         "read: No such file or directory" in missing.stderr,
                         f"extension marker must be absent: {missing}")
        info = configparser.ConfigParser(interpolation=None)
        info.read_string(driver.cli_success("run", "--user", app, "read", "/.flatpak-info"))
        extensions = info.get("Instance", "app-extensions", fallback="").split(";")
        driver.check((f"{extension.split('/')[1]}={commit}" in extensions) == installed,
                     f"sandbox extension commit: installed={installed}, got {extensions}")
        mountinfo = driver.cli_success("run", "--user", app, "read", "/proc/self/mountinfo")
        bindings = [line.split() for line in mountinfo.splitlines()
                    if len(line.split()) > 5 and line.split()[4] == "/app/data"]
        driver.check(bool(bindings) == installed,
                     f"sandbox extension mount: installed={installed}, got {bindings}")
        if installed:
            driver.check(len(bindings) == 1 and "ro" in bindings[0][5].split(","),
                         f"extension mount must be read-only: {bindings}")

    state(False)
    driver.cli_success("install", "--user", "--noninteractive", origin, extension)
    state(True)
    driver.cli_success("uninstall", "--user", "--noninteractive", "--no-related", extension)
    state(False)
