"""Build and smoke-test a standalone PyInstaller executable for snow-agent."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from zipfile import ZipFile

EXE = "snow.exe" if os.name == "nt" else "snow"
ROOT = Path(__file__).resolve().parents[1]


def package_version() -> str:
    init_py = ROOT / "src" / "snow_agent" / "__init__.py"
    for line in init_py.read_text(encoding="utf-8").splitlines():
        if line.startswith("__version__ = "):
            return line.split('"', 2)[1]
    raise SystemExit(f"Could not parse __version__ from {init_py}")


def platform_tag() -> str:
    system = platform.system().lower()
    os_name = {"darwin": "macos", "linux": "linux", "windows": "windows"}.get(system, system)
    machine = platform.machine().lower()
    arch = {
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(machine, machine)
    return f"{os_name}-{arch}"


def _entry_script(path: Path) -> None:
    path.write_text(
        "from __future__ import annotations\n"
        "import sys\n"
        "from snow_agent.entrypoints.cli import main\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n",
        encoding="utf-8",
    )


def build_bundle(
    *,
    mode: str,
    dist_dir: Path,
    work_dir: Path,
    pyinstaller_python: Path,
) -> Path:
    entry = work_dir / "_snow_entry.py"
    work_dir.mkdir(parents=True, exist_ok=True)
    dist_dir.mkdir(parents=True, exist_ok=True)
    _entry_script(entry)

    cmd = [
        str(pyinstaller_python),
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        f"--{mode}",
        "--name",
        "snow",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir / "build"),
        "--specpath",
        str(work_dir),
        "--paths",
        str(ROOT / "src"),
        "--collect-submodules",
        "snow_agent",
        "--collect-data",
        "snow_agent",
        "--collect-data",
        "textual",
        "--collect-submodules",
        "textual.widgets",
        "--collect-submodules",
        "rich._unicode_data",
        "--copy-metadata",
        "anthropic",
        "--copy-metadata",
        "openai",
        "--copy-metadata",
        "textual",
        "--copy-metadata",
        "httpx2",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "_pytest",
        "--exclude-module",
        "ruff",
        str(entry),
    ]
    subprocess.run(cmd, cwd=ROOT, check=True)
    if mode == "onefile":
        return dist_dir / EXE
    return dist_dir / "snow" / EXE


def smoke_test(binary: Path, expected_version: str, alias: Path | None = None) -> None:
    binary = binary.resolve()
    with tempfile.TemporaryDirectory(prefix="snow-standalone-smoke-") as tmp:
        tmp_path = Path(tmp)
        config_dir = tmp_path / "config"
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
        }
        env["SNOW_AGENT_CONFIG_DIR"] = str(config_dir)

        def run_snow(*args: str, executable: Path = binary) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [str(executable), *args],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                check=True,
                timeout=30,
            )

        for executable in (binary, alias) if alias is not None else (binary,):
            version_words = run_snow("--version", executable=executable).stdout.split()
            if expected_version not in version_words:
                raise SystemExit(f"Expected version {expected_version!r} from {executable}")

        for cmd in (
            ("--help", "--json"),
            ("agent", "chat", "--help", "--json"),
            ("doctor", "--json"),
            ("delegate", "targets", "--json"),
            ("agent", "providers", "--json"),
            ("-p", "--help", "--json"),
            ("config", "show", "--json"),
        ):
            out = run_snow(*cmd).stdout
            parsed = json.loads(out)
            if not isinstance(parsed, dict):
                raise SystemExit(f"snow {' '.join(cmd)} did not return a JSON object")

        # Verify frozen internal-module subprocess dispatch via daemon start/status/stop.
        started = json.loads(run_snow("daemon", "start", "--json").stdout)
        try:
            if not started.get("started"):
                raise SystemExit(f"daemon failed to start: {started}")
            status = json.loads(run_snow("daemon", "status", "--json").stdout)
            if not status.get("running"):
                raise SystemExit(f"daemon status not running: {status}")
        finally:
            stopped = json.loads(run_snow("daemon", "stop", "--json").stdout)
            if not stopped.get("stopped"):
                raise SystemExit(f"daemon did not stop: {stopped}")

    print(f"Standalone smoke test passed for {binary} (v{expected_version}).")


def package_archive(
    *,
    mode: str,
    dist_dir: Path,
    output_dir: Path,
    version: str,
    target_tag: str,
) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"snow-agent-v{version}-{target_tag}"
    ext = "zip" if os.name == "nt" else "tar.gz"
    archive_path = output_dir / f"{stem}.{ext}"
    with tempfile.TemporaryDirectory(prefix="snow-stage-") as stage:
        stage_root = Path(stage) / stem
        stage_root.mkdir(parents=True)
        if mode == "onefile":
            shutil.copy2(dist_dir / EXE, stage_root / EXE)
        else:
            shutil.copytree(dist_dir / "snow", stage_root, dirs_exist_ok=True, symlinks=True)
        if os.name == "nt":
            shutil.copy2(stage_root / EXE, stage_root / "snow-agent.exe")
            shutil.make_archive(str(output_dir / stem), "zip", stage, stem)
        else:
            (stage_root / "snow").chmod(0o755)
            alias = stage_root / "snow-agent"
            if alias.exists() or alias.is_symlink():
                alias.unlink()
            alias.symlink_to("snow")
            with tarfile.open(archive_path, "w:gz") as tar:
                tar.add(stage_root, arcname=stem)

    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    checksum_path = output_dir / f"{archive_path.name}.sha256"
    checksum_path.write_text(f"{digest}  {archive_path.name}\n", encoding="utf-8")
    print(f"Packaged {archive_path} ({archive_path.stat().st_size / (1024 * 1024):.1f} MiB)")
    return archive_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("onedir", "onefile"), default="onedir")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist-standalone")
    parser.add_argument("--target", default=platform_tag(), help="platform tag, e.g. linux-x86_64")
    parser.add_argument("--skip-smoke", action="store_true")
    parser.add_argument("--skip-archive", action="store_true")
    args = parser.parse_args()
    actual_target = platform_tag()
    if args.target != actual_target:
        parser.error(f"--target {args.target} does not match this interpreter ({actual_target})")

    version = package_version()
    with tempfile.TemporaryDirectory(prefix="snow-pyinstaller-") as tmp:
        tmp_path = Path(tmp)
        dist_dir = tmp_path / "dist"
        work_dir = tmp_path / "work"
        binary = build_bundle(
            mode=args.mode,
            dist_dir=dist_dir,
            work_dir=work_dir,
            pyinstaller_python=Path(sys.executable),
        )
        if not args.skip_archive:
            archive = package_archive(
                mode=args.mode,
                dist_dir=dist_dir,
                output_dir=args.output_dir,
                version=version,
                target_tag=args.target,
            )
            if not args.skip_smoke:
                unpacked = tmp_path / "unpacked"
                if archive.suffix == ".zip":
                    with ZipFile(archive) as zipped:
                        zipped.extractall(unpacked)
                else:
                    with tarfile.open(archive, "r:gz") as tar:
                        tar.extractall(unpacked, filter="data")
                bundle = unpacked / f"snow-agent-v{version}-{args.target}"
                if args.mode == "onedir" and not (bundle / "_internal").is_dir():
                    raise SystemExit(f"Missing bundled runtime in {archive}")
                alias = bundle / ("snow-agent.exe" if os.name == "nt" else "snow-agent")
                if os.name != "nt" and not alias.is_symlink():
                    raise SystemExit(f"Missing snow-agent symlink in {archive}")
                smoke_test(bundle / EXE, version, alias)
        elif not args.skip_smoke:
            smoke_test(binary, version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
