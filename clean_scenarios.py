# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise extra-data cleanup through user installation and deployment APIs."""

from __future__ import annotations

import hashlib
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from regression_scenarios import PreparedRepository

if TYPE_CHECKING:
    from fixture_manifest import FixtureManifest
    from run import Driver, RepositoryServer


def run(driver: Driver, repository: RepositoryServer, url: str,
        fixture: FixtureManifest, name: str) -> None:
    from run import DiagnosticFailure, RepositoryServer, UnsupportedCapability

    ref = f"app/{fixture['app']}/{fixture['arch']}/{fixture['branch']}"
    repo = PreparedRepository(driver, fixture)
    tree = driver.root / "extra-data-app"
    shutil.copytree(Path(fixture["directory"]) / fixture["assets"]["app_tree"], tree)
    payload = b"blackbox installer payload\n"
    server = RepositoryServer(driver.root / "downloads")
    source = server.fixtures / server.version / "installer"
    source.parent.mkdir(parents=True)
    source.write_bytes(payload)

    def check_deployment(commit: str) -> None:
        driver.query(ref, commit)
        location = Path(driver.cli_success("info", "--user", "--show-location", ref))
        installed = location / "files/extra/installer"
        driver.check(installed.is_file() and installed.read_bytes() == payload,
                     "deployed extra data must retain the original installer bytes")

    with server.serving() as base:
        with (tree / "metadata").open("a") as metadata:
            metadata.write(f"\n[Extra Data]\nuri={base}/installer\nsize={len(payload)}\n"
                           f"checksum={hashlib.sha256(payload).hexdigest()}\n")
        for args in (("build-export", "--disable-sandbox", str(repo.path), str(tree),
                      fixture["branch"]), ("build-update-repo", str(repo.path))):
            result = driver.external_call(["flatpak", *args], "setup")
            if result.returncode:
                raise DiagnosticFailure(f"extra-data fixture preparation failed: {result.stderr}")
        commit = repo.ostree("rev-parse", ref)
        driver.cli_success("remote-add", "--user", "--no-gpg-verify", "extra", str(repo.path))
        install = ("install", "--user", "--noninteractive")
        driver.cli_success(*install, "extra", ref)
        check_deployment(commit)
        if not re.search(r"(?m)^\s+clean\s", driver.cli_success("--help")):
            raise UnsupportedCapability("installed extra data, but target has no clean command")

        source.unlink()
        driver.cli_success("clean", "--user", "--dry-run")
        driver.cli_success(*install, "--reinstall", "--no-pull", "extra", ref)
        check_deployment(commit)
        driver.cli_success("clean", "--user")
        check_deployment(commit)
        failed = driver.cli_call(*install, "--reinstall", "--no-pull", "extra", ref)
        driver.check(failed.returncode > 0 and "extra data missing" in failed.stderr.lower(),
                     f"offline reinstall must diagnose missing extra data: {failed.stderr}")
        check_deployment(commit)
        source.write_bytes(payload)
        server.requests.clear()
        driver.cli_success(*install, "--reinstall", "extra", ref)
        driver.check(any(request["path"] == "/installer" for request in server.requests),
                     "online reinstall must download the cleaned installer again")
        check_deployment(commit)
