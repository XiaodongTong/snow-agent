"""Smoke-test the final npm packages and release installers on their native OS."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from urllib.parse import urlsplit

from build_npm import PACKAGE, PLATFORMS
from build_standalone import package_version

GITHUB = "https://github.com/snow-ai-labs/snow-agent/releases/download"
WINDOWS = os.name == "nt"


@contextmanager
def serve(root: Path) -> Iterator[tuple[str, set[str]]]:
    packages = {}
    for path in (root / "npm").glob("*.tgz"):
        with tarfile.open(path, "r:gz") as package:
            manifest = json.load(package.extractfile("package/package.json"))
        with path.open("rb") as file:
            integrity = base64.b64encode(hashlib.file_digest(file, "sha512").digest()).decode()
        packages[manifest["name"]] = (manifest, path.name, integrity)
    requested: set[str] = set()

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            route = urlsplit(self.path).path
            requested.add(route)
            name = route.lstrip("/")
            if name in packages:
                manifest, filename, integrity = packages[name]
                version = manifest["version"]
                body = json.dumps({
                    "name": name,
                    "dist-tags": {"latest": version},
                    "versions": {version: {
                        **manifest,
                        "dist": {
                            "tarball": f"{url}/npm/{filename}",
                            "integrity": f"sha512-{integrity}",
                        },
                    }},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if route.startswith("/download/"):
                self.path = "/github/" + route.rsplit("/", 1)[-1]
            super().do_GET()

    with ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(root))) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield url, requested
        finally:
            server.shutdown()
            worker.join()


def run(args, *, env: dict[str, str], cwd: Path, check: bool = True):
    process = subprocess.run(
        args, env=env, cwd=cwd, check=False, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=90,
    )
    if check and process.returncode:
        raise SystemExit(
            f"{args[0]} exited with {process.returncode}\n{process.stdout}{process.stderr}"
        )
    return process


def commands_on_path(bin_dir: Path, env: dict[str, str]) -> dict[str, str]:
    return {**env, "PATH": str(bin_dir) + os.pathsep + env["PATH"]}


def command(name: str) -> list[str]:
    if WINDOWS:
        return [os.environ["COMSPEC"], "/d", "/c", f"{name}.cmd"]
    return [name]


def install_by_script(root: Path, work: Path, url: str, env: dict[str, str]) -> Path:
    name = "install.ps1" if WINDOWS else "install.sh"
    source = (root / "github" / name).read_text(encoding="utf-8")
    script = work / name
    script.write_text(source.replace(GITHUB, f"{url}/download"), encoding="utf-8")
    prefix = work / "Snow Install"
    env = {
        **env,
        "SNOW_INSTALL_DIR": str(prefix),
        "SNOW_TEST_SCRIPT": str(script),
        "SNOW_TEST_VERSION": f"snow-agent {package_version()}",
    }
    if WINDOWS:
        args = [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "$ErrorActionPreference = 'Stop'; "
            "$userPath = [Environment]::GetEnvironmentVariable('Path', 'User'); "
            "try { & ([ScriptBlock]::Create([IO.File]::ReadAllText($env:SNOW_TEST_SCRIPT))) "
            "-InstallDir $env:SNOW_INSTALL_DIR; "
            "$bin = Join-Path ([IO.Path]::GetFullPath($env:SNOW_INSTALL_DIR)) 'bin'; "
            "$installedPath = [Environment]::GetEnvironmentVariable('Path', 'User'); "
            "$inProcess = ($env:Path -split ';') -contains $bin; "
            "$inUser = ($installedPath -split ';') -contains $bin; "
            "if (!$inProcess -or !$inUser) "
            "{ throw \"Expected $bin in PATH (process=$inProcess, user=$inUser).\" }; "
            "$reported = & $env:COMSPEC /d /c snow.cmd --version; "
            "if ($LASTEXITCODE -ne 0 -or $reported -cne $env:SNOW_TEST_VERSION) "
            "{ throw \"Snow could not be run from PATH ($reported).\" } } "
            "finally { [Environment]::SetEnvironmentVariable('Path', $userPath, 'User') }",
        ]
    else:
        args = ["sh", str(script)]

    run(args, env=env, cwd=work)
    run(args, env=env, cwd=work)  # Reinstalling the same release uses the existing bundle.
    if not WINDOWS:
        profile = Path(env["HOME"]) / ".bashrc"
        result = run(["bash", "-c", '. "$HOME/.bashrc"; command -v snow'], env=env, cwd=work)
        if (
            result.stdout.strip() != str(prefix / "bin" / "snow")
            or len(profile.read_text().splitlines()) != 2
        ):
            raise SystemExit("Snow was not added to the shell profile exactly once.")

    current = prefix / "current"
    previous = current.read_bytes()
    checksums = root / "github" / "SHA256SUMS.txt"
    original = checksums.read_bytes()
    try:
        checksums.write_bytes(b"".join(b"0" * 64 + line[64:] for line in original.splitlines(True)))
        result = run(args, env=env, cwd=work, check=False)
        output = result.stdout + result.stderr
        if result.returncode == 0 or "SHA-256 verification failed" not in output:
            raise SystemExit("The installer accepted an invalid checksum table.")
    finally:
        checksums.write_bytes(original)
    if current.read_bytes() != previous:
        raise SystemExit("The installer changed the active version after checksum failure.")
    return prefix / "bin"


def check_wizard(env: dict[str, str], cwd: Path) -> None:
    expected = "Select a model provider"
    args = command("snow")
    if not WINDOWS:
        import pexpect

        terminal = pexpect.spawn(
            args[0], args[1:], env=env, cwd=str(cwd), dimensions=(30, 100), encoding="utf-8"
        )
        try:
            terminal.expect_exact(expected, timeout=20)
        finally:
            terminal.close(force=True)
        return

    from winpty import PtyProcess

    terminal = PtyProcess.spawn(args, env=env, cwd=str(cwd), dimensions=(30, 100))
    chunks: Queue[str] = Queue()

    def read_terminal() -> None:
        try:
            while True:
                if chunk := terminal.read():
                    chunks.put(chunk)
        except (EOFError, OSError):
            chunks.put("")

    reader = Thread(target=read_terminal, daemon=True)
    reader.start()
    deadline = monotonic() + 20
    transcript = ""
    try:
        while expected not in transcript:
            try:
                chunk = chunks.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                chunk = ""
            if not chunk:
                raise SystemExit(f"First-run wizard did not open:\n{transcript[-4000:]}")
            transcript += chunk
    finally:
        terminal.close(force=True)
        reader.join(timeout=2)


def check_installed(bin_dir: Path, env: dict[str, str], work: Path) -> None:
    work.mkdir()
    env = commands_on_path(bin_dir, {**env, "SNOW_AGENT_CONFIG_DIR": str(work / "config")})
    for name in ("snow", "snow-agent"):
        result = run([*command(name), "--version"], env=env, cwd=work)
        if result.stdout.strip() != f"snow-agent {package_version()}":
            raise SystemExit(f"Unexpected installed version: {result.stdout!r}")
    check_wizard(env, work)
    run([*command("snow"), "daemon", "start", "--json"], env=env, cwd=work)
    try:
        result = run([*command("snow"), "daemon", "status", "--json"], env=env, cwd=work)
        if not json.loads(result.stdout)["running"]:
            raise SystemExit("The installed daemon did not start.")
    finally:
        run([*command("snow"), "daemon", "stop", "--json"], env=env, cwd=work)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", type=Path)
    parser.add_argument("--target", required=True, choices=PLATFORMS)
    args = parser.parse_args()
    root = args.release.resolve()

    with tempfile.TemporaryDirectory(prefix="snow-install-") as temp:
        work = Path(temp)
        home = work / "home"
        home.mkdir()
        env = {key: value for key, value in os.environ.items()
               if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "ZDOTDIR"}}
        env.update(
            HOME=str(home), SHELL="bash", XDG_CACHE_HOME=str(work / "cache"),
            LOCALAPPDATA=str(work / "local"), NO_PROXY="127.0.0.1", no_proxy="127.0.0.1",
            SNOW_AGENT_CATALOG_URL="http://127.0.0.1:1/api.json", SNOW_AGENT_NOTIFY="0",
            TERM="xterm-256color",
        )
        npm = shutil.which("npm.cmd" if WINDOWS else "npm")
        if npm is None:
            raise SystemExit("npm is required to verify installer packages.")
        npm_prefix = work / "npm"
        with serve(root) as (url, requests):
            run(
                [npm, "install", "-g", "--prefix", str(npm_prefix), "--registry", url,
                 "--cache", str(work / "npm-cache"),
                 "--ignore-scripts", "--no-audit", "--no-fund", "--fetch-retries=0", PACKAGE],
                env=env, cwd=work,
            )
            tarballs = {
                route for route in requests if route.startswith("/npm/") and route.endswith(".tgz")
            }
            version = package_version()
            expected = {
                f"/npm/{PLATFORMS[args.target].name}-{version}.tgz",
                f"/npm/{PACKAGE}-{version}.tgz",
            }
            if tarballs != expected:
                raise SystemExit(f"Unexpected npm downloads: {tarballs}")
            script_bin = install_by_script(root, work, url, env)

        # The private registry is gone before the launcher's first extraction and start.
        npm_bin = npm_prefix if WINDOWS else npm_prefix / "bin"
        check_installed(npm_bin, env, work / "npm-smoke")
        check_installed(script_bin, env, work / "script-smoke")
    print(f"Verified npm and script installs for {args.target}.")


if __name__ == "__main__":
    main()
