"""Verify package files in the wheel and sdist and smoke-test an isolated install."""

from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import tarfile
import tempfile
import venv
from pathlib import Path
from zipfile import ZipFile

from check_source_budget import SOURCE_ROOT, production_files


def check_contents(wheel: Path, sdist: Path) -> None:
    expected = {path.relative_to(SOURCE_ROOT).as_posix() for path in production_files(SOURCE_ROOT)}
    with ZipFile(wheel) as package:
        wheel_paths = {
            name.removeprefix("snow_agent/")
            for name in package.namelist()
            if name.startswith("snow_agent/")
        }
    prefix = f"{sdist.name.removesuffix('.tar.gz')}/src/snow_agent/"
    with tarfile.open(sdist, "r:gz") as package:
        sdist_paths = {
            member.name.removeprefix(prefix)
            for member in package
            if member.isfile() and member.name.startswith(prefix)
        }
    for archive, paths in ((wheel, wheel_paths), (sdist, sdist_paths)):
        missing = expected - paths
        if missing:
            raise SystemExit(f"{archive.name} is missing: {', '.join(sorted(missing))}")


def check_install(wheel: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="snow-dist-") as temp:
        directory = Path(temp)
        env = {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}
        venv.EnvBuilder(with_pip=True).create(directory / "venv")
        scripts = directory / "venv" / ("Scripts" if os.name == "nt" else "bin")
        python = scripts / ("python.exe" if os.name == "nt" else "python")
        subprocess.run(
            [python, "-m", "pip", "install", "--disable-pip-version-check", wheel.resolve()],
            cwd=directory,
            env=env,
            check=True,
        )
        for name in ("snow", "snow-agent"):
            launcher = scripts / (f"{name}.exe" if os.name == "nt" else name)
            result = subprocess.check_output(
                [launcher, "agent", "chat", "--help", "--json"],
                cwd=directory,
                env=env,
            )
            if not isinstance(json.loads(result), dict):
                raise SystemExit(f"{name} did not produce structured help")
        subprocess.run(
            [
                python,
                "-I",
                "-c",
                """
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from snow_agent.core.agent_capability_tools import AgentTools
from snow_agent.core.agent_subagent_roles import BUILTIN_SUBAGENT_ROLES
from snow_agent.core.model_thinking import load_thinking_mappings
from snow_agent.entrypoints.tui import AgentTuiApp, ProviderSetupApp
from snow_agent.runtime.worker import Worker

assert load_thinking_mappings()
assert files("snow_agent.adapters").joinpath("zcode_runtime.mjs").is_file()
assert AgentTuiApp and ProviderSetupApp and Worker
with TemporaryDirectory() as root:
    tools = AgentTools(Path(root), config_dir=Path(root) / "config")
    roles = tools.load_subagent_roles()
    assert BUILTIN_SUBAGENT_ROLES and set(roles.roles) == set(BUILTIN_SUBAGENT_ROLES)
    assert not roles.errors
""",
            ],
            cwd=directory,
            env=env,
            check=True,
        )


def glob_single(path: Path) -> str:
    if path.is_file():
        return str(path)
    matches = glob.glob(str(path))
    if len(matches) != 1:
        raise SystemExit(f"Expected one artifact for {path}, found {len(matches)}")
    return matches[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("sdist", type=Path)
    args = parser.parse_args()
    # PowerShell passes wildcard arguments to native commands literally.
    wheel, sdist = [Path(glob_single(path)) for path in (args.wheel, args.sdist)]
    check_contents(wheel, sdist)
    check_install(wheel)
    print("Distribution contents and isolated wheel smoke passed.")


if __name__ == "__main__":
    main()
