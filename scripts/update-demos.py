#!/usr/bin/env python3
"""Rebuild browser demos whose published source commits have changed."""

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import urlopen

SITE = Path(__file__).resolve().parent.parent
APPS_FILE = SITE / "showcase/apps.json"
SOURCE_BRANCH = "main"


def git_output(*args, cwd=SITE):
    return subprocess.check_output(["git", *args], cwd=cwd, text=True).strip()


def prepare_drift(build_root):
    lockfile = (build_root / "pubspec.lock").read_text(encoding="utf-8")
    drift = re.search(r'^  drift:\n(?:^    [^\n]*\n)*?^    version: "?([0-9]+\.[0-9]+\.[0-9]+)"?$', lockfile, re.M)
    if drift is None:
        raise RuntimeError("Could not find a stable Drift version in pubspec.lock.")
    release = f"https://github.com/simolus3/drift/releases/download/drift-{drift[1]}"
    for filename in ("drift_worker.js", "sqlite3.wasm"):
        subprocess.run(
            ["curl", "--fail", "--silent", "--show-error", "--location", "--retry", "2",
             "--output", build_root / "web" / filename, f"{release}/{filename}"],
            check=True,
        )


def update(app, dry_run):
    slug = app["slug"]
    url = f"https://github.com/bernaferrari/{app['repo']}.git"
    project_pages = app.get("deployment") == "project-pages"
    marker_dir = SITE / "showcase" / slug if project_pages else SITE / slug
    current = marker_dir / "source-commit.txt"
    installed = current.read_text(encoding="ascii").strip() if current.is_file() else ""
    remote = git_output("ls-remote", "--exit-code", url, f"refs/heads/{SOURCE_BRANCH}")
    revision = remote.split()[0]
    if project_pages:
        marker_url = f"https://bernaferrari.github.io/{slug}/source-commit.txt?ref={revision}"
        try:
            with urlopen(marker_url, timeout=15) as response:
                published = response.read().decode("ascii").strip()
        except HTTPError as error:
            if error.code != 404:
                raise
            published = ""
        if published != revision:
            raise RuntimeError(f"Project Pages has not published {revision[:12]} yet.")
    if revision == installed and (project_pages or (marker_dir / "index.html").is_file()):
        print(f"{slug}: up to date ({revision[:12]})", flush=True)
        return

    print(f"{slug}: {installed[:12] or 'untracked'} → {revision[:12]}", flush=True)
    if dry_run:
        return

    with TemporaryDirectory(prefix=f"pages-{slug}-") as temp:
        source = Path(temp) / "source"
        subprocess.run(
            ["git", "clone", "--quiet", "--depth", "1", "--branch", SOURCE_BRANCH, url, source],
            check=True,
        )
        if git_output("rev-parse", "HEAD", cwd=source) != revision:
            raise RuntimeError("The source branch moved during clone. Run the updater again.")
        showcase_assets = {
            SITE / destination: (source / asset).read_bytes()
            for destination, asset in app.get("showcaseAssets", {}).items()
        }
        if project_pages:
            for destination, data in showcase_assets.items():
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
            current.write_text(revision + "\n", encoding="ascii")
            print(f"{slug}: verified live build and refreshed showcase assets", flush=True)
            return
        if (source / ".gitmodules").is_file():
            subprocess.run(["git", "submodule", "update", "--init", "--recursive"],
                           cwd=source, check=True)
        if app.get("platform") == "flutter":
            build_root = source / app.get("buildDirectory", ".")
            if app.get("flutterDrift"):
                prepare_drift(build_root)
            subprocess.run(
                ["flutter", "build", "web", "--release", "--base-href", f"/{slug}/",
                 *app.get("buildArgs", [])],
                cwd=build_root, check=True,
            )
            distribution = build_root / "build/web"
        else:
            module = app["module"]
            subprocess.run(
                ["./gradlew", f":{module}:wasmJsBrowserDistribution", "--console=plain"],
                cwd=source, check=True, env={**os.environ, "COREPACK_ENABLE_PROJECT_SPEC": "0"},
            )
            distribution = source / module / "build/dist/wasmJs/productionExecutable"
        command = [
            sys.executable, SITE / "scripts/import-demo.py", slug, distribution,
            "--source-commit", revision,
        ]
        if "socialCard" in app:
            command += ["--social-card", source / app["socialCard"]["source"]]
        if (source / "LICENSE").is_file():
            command += ["--license", source / "LICENSE"]
        subprocess.run(command, check=True)
        for destination, data in showcase_assets.items():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        print(f"{slug}: imported {revision[:12]}", flush=True)


def main():
    apps = {app["slug"]: app for app in json.loads(APPS_FILE.read_text(encoding="utf-8"))}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("demos", nargs="*", metavar="demo", help="Demo paths (default: all managed demos)")
    parser.add_argument("--dry-run", action="store_true", help="Check revisions without building")
    args = parser.parse_args()
    for slug in args.demos:
        if slug not in apps:
            parser.error(f"Unknown demo {slug!r}. Choose from {', '.join(apps)}.")

    # Keep the lock outside the published site and share it across updater runs.
    lock_path = Path(git_output("rev-parse", "--path-format=absolute", "--git-path", "update-demos.lock"))
    failed = False
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Another demo update is running in this checkout.")
        for slug in dict.fromkeys(args.demos or apps):
            try:
                update(apps[slug], args.dry_run)
            except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
                print(f"{slug}: update failed: {error}", file=sys.stderr, flush=True)
                failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
