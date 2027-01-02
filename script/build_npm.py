"""Pack the npm launcher and its three precompiled platform dependencies."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple

from build_standalone import ROOT, package_version

PACKAGE = "snow-agent"
REPOSITORY = "git+https://github.com/snow-ai-labs/snow-agent.git"


class PlatformPackage(NamedTuple):
    name: str
    os_name: str
    cpu: str
    extension: str


PLATFORMS = {
    "macos-arm64": PlatformPackage("snow-agent-macos-arm64", "darwin", "arm64", "tar.gz"),
    "linux-x86_64": PlatformPackage("snow-agent-linux-x64", "linux", "x64", "tar.gz"),
    "windows-x86_64": PlatformPackage("snow-agent-windows-x86_64", "win32", "x64", "zip"),
}


def pack(directory: Path, manifest: dict, output_dir: Path) -> None:
    (directory / "package.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    shutil.copy2(ROOT / "LICENSE", directory)
    subprocess.run(
        ["npm", "pack", "--ignore-scripts", "--pack-destination", str(output_dir)],
        cwd=directory,
        check=True,
    )


def build(archive_dir: Path, output_dir: Path, stage: Path) -> None:
    version = package_version()
    shared = {
        "version": version,
        "license": "MIT",
        "repository": {"type": "git", "url": REPOSITORY},
        "publishConfig": {"access": "public", "registry": "https://registry.npmjs.org/"},
    }
    dependencies = {}
    targets = {}
    for target, (name, os_name, cpu, extension) in PLATFORMS.items():
        dependencies[name] = version
        targets[f"{os_name}-{cpu}"] = name
        stem = f"{PACKAGE}-v{version}-{target}"
        archive = archive_dir / f"{stem}.{extension}"
        with archive.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        checksum_file = archive.with_name(f"{archive.name}.sha256")
        if checksum_file.read_text(encoding="utf-8").split() != [digest, archive.name]:
            raise SystemExit(f"Checksum mismatch for {archive}")

        directory = stage / target
        directory.mkdir()
        shutil.copy2(archive, directory)
        manifest = {
            **shared,
            "name": name,
            "description": f"Snow Agent executable bundle for {target}",
            "os": [os_name],
            "cpu": [cpu],
            "files": [archive.name],
            "snowBundle": {"file": archive.name, "root": stem, "sha256": digest},
        }
        if os_name == "linux":
            manifest["libc"] = "glibc"
        pack(directory, manifest, output_dir)

    directory = stage / PACKAGE
    directory.mkdir()
    shutil.copy2(ROOT / "packaging" / "npm" / "launcher.cjs", directory)
    shutil.copy2(ROOT / "README.md", directory)
    pack(
        directory,
        {
            **shared,
            "name": PACKAGE,
            "description": "Local AI agent orchestration and delegation CLI",
            "bin": {"snow": "launcher.cjs", "snow-agent": "launcher.cjs"},
            "engines": {"node": ">=20"},
            "files": ["launcher.cjs"],
            "optionalDependencies": dependencies,
            "snowTargets": targets,
        },
        output_dir,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    output_dir = args.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="snow-npm-pack-") as temp:
        build(args.archive_dir.resolve(), output_dir, Path(temp))


if __name__ == "__main__":
    main()
