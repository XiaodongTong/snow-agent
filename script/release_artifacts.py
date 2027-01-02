"""Assemble GitHub Release assets and resume publishing verified distributions."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
from pathlib import Path

from build_npm import PACKAGE, PLATFORMS
from build_standalone import ROOT, package_version


def digest(path: Path, algorithm: str = "sha256"):
    with path.open("rb") as file:
        return hashlib.file_digest(file, algorithm)


def registry_metadata(url: str):
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def render_installers(output: Path) -> None:
    tag = f"v{package_version()}"
    output.mkdir(parents=True, exist_ok=True)
    for name in ("install.sh", "install.ps1"):
        source = (ROOT / "script" / name).read_text(encoding="utf-8")
        (output / name).write_text(source.replace("@SNOW_RELEASE_TAG@", tag), encoding="utf-8")


def assemble(archives: Path, output: Path) -> None:
    tag = f"v{package_version()}"
    output.mkdir(parents=True, exist_ok=True)
    checksums = []
    for target, platform in PLATFORMS.items():
        name = f"snow-agent-{tag}-{target}.{platform.extension}"
        archive = archives / name
        checksum = digest(archive).hexdigest()
        if (archives / f"{name}.sha256").read_text(encoding="utf-8").split() != [checksum, name]:
            raise SystemExit(f"Checksum mismatch for {archive}")
        shutil.copy2(archive, output)
        checksums.append(f"{checksum}  {name}\n")
    (output / "SHA256SUMS.txt").write_text("".join(checksums), encoding="utf-8")
    render_installers(output)


def prepare_pypi(directory: Path) -> None:
    files = sorted(directory.iterdir())
    if len(files) != 2:
        raise SystemExit("Expected a PyPI wheel and sdist.")
    metadata = registry_metadata(f"https://pypi.org/pypi/snow-agent/{package_version()}/json")
    published = {
        item["filename"]: item["digests"]["sha256"]
        for item in (metadata or {}).get("urls", [])
    }
    for path in files:
        if path.name in published:
            if published[path.name] != digest(path).hexdigest():
                raise SystemExit(f"PyPI already serves different bytes for {path.name}.")
            print(f"Already published on PyPI: {path.name}")
            path.unlink()
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        print(f"publish={'true' if any(directory.iterdir()) else 'false'}", file=output)


def publish_npm(directory: Path) -> None:
    version = package_version()
    names = [platform.name for platform in PLATFORMS.values()] + [PACKAGE]
    for name in names:
        path = directory / f"{name}-{version}.tgz"
        with tarfile.open(path, "r:gz") as package:
            manifest = json.load(package.extractfile("package/package.json"))
        if (manifest["name"], manifest["version"]) != (name, version):
            raise SystemExit(f"Unexpected npm package in {path}")
        metadata = registry_metadata(f"https://registry.npmjs.org/{name}/{version}")
        if metadata is None:
            subprocess.run(["npm", "publish", str(path), "--access", "public"], check=True)
            continue
        integrity = "sha512-" + base64.b64encode(digest(path, "sha512").digest()).decode("ascii")
        if integrity != metadata["dist"]["integrity"]:
            raise SystemExit(f"npm already serves different bytes for {name}@{version}.")
        print(f"Already published on npm: {name}@{version}")


def stage_github(directory: Path) -> None:
    tag = os.environ["GITHUB_REF_NAME"]
    view = ["gh", "release", "view", tag, "--json", "databaseId,isDraft"]
    result = subprocess.run(view, text=True, capture_output=True)
    if result.returncode:
        if "release not found" not in result.stderr.lower():
            raise SystemExit(result.stderr)
        subprocess.run(
            ["gh", "release", "create", tag, "--draft", "--verify-tag",
             "--title", tag, "--generate-notes"],
            check=True,
        )
        result = subprocess.run(view, text=True, capture_output=True, check=True)
    release = json.loads(result.stdout)
    endpoint = f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/{release['databaseId']}/assets"
    pages = json.loads(subprocess.check_output(["gh", "api", "--paginate", "--slurp", endpoint]))
    published = {item["name"]: item for page in pages for item in page}
    pending = []
    for path in sorted(directory.iterdir()):
        item = published.get(path.name)
        if item is None:
            pending.append(str(path))
        elif item.get("state") == "starter" and release["isDraft"]:
            # GitHub can leave an empty asset behind after a failed upstream upload.
            subprocess.run(
                ["gh", "api", "--method", "DELETE",
                 f"repos/{os.environ['GITHUB_REPOSITORY']}/releases/assets/{item['id']}"],
                check=True,
            )
            pending.append(str(path))
        elif (
            item.get("state") != "uploaded"
            or item.get("digest") != "sha256:" + digest(path).hexdigest()
        ):
            raise SystemExit(f"GitHub has a conflicting or incomplete asset: {path.name}.")
    if pending:
        if not release["isDraft"]:
            raise SystemExit(f"GitHub Release {tag} is public and missing assets.")
        subprocess.run(["gh", "release", "upload", tag, *pending], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    assembly = commands.add_parser("assemble")
    assembly.add_argument("archives", type=Path)
    assembly.add_argument("output", type=Path)
    for command in ("render-installers", "prepare-pypi", "publish-npm", "stage-github"):
        commands.add_parser(command).add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.command == "assemble":
        assemble(args.archives, args.output)
    else:
        actions = {
            "render-installers": render_installers,
            "prepare-pypi": prepare_pypi,
            "publish-npm": publish_npm,
            "stage-github": stage_github,
        }
        actions[args.command](args.directory)


if __name__ == "__main__":
    main()
