"""User-level configuration: paired devices and reusable commands.

Stored as a single JSON document with ``schema_version``. Writes are atomic
(temp file + fsync + rename) and serialised with an flock lock file, so
concurrent processes never lose updates. The directory is kept owner-only
(0700) and the config file 0600. ``SNOW_AGENT_CONFIG_DIR`` overrides the
location (used by tests); the default is ``~/.snow-agent`` for installed
releases and ``~/.snow-agent-dev`` when running directly from a source
checkout.

Schema 2 hosts are paired devices (``transport: http``) carrying the pairing
address and the long-term calling credential. Schema 1 documents — written
before pairing existed — still parse: their SSH records load as legacy
``transport: ssh`` entries that never crash anything but guide the user to
re-pair when used.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from .errors import SnowError

SCHEMA_VERSION = 2
CONFIG_FILENAME = "config.json"
LOCK_FILENAME = "config.lock"
CONFIG_DIR_ENV = "SNOW_AGENT_CONFIG_DIR"
DEFAULT_CONFIG_DIRNAME = ".snow-agent"
DEV_CONFIG_DIRNAME = ".snow-agent-dev"


def is_dev_runtime(package_file: str | Path | None = None) -> bool:
    """Return True when snow_agent runs directly from a source checkout."""
    path = Path(package_file if package_file is not None else __file__).resolve()
    # Checkout layout: <repo>/src/snow_agent/core/config.py
    src_dir = path.parent.parent.parent
    return src_dir.name == "src" and (src_dir.parent / "pyproject.toml").is_file()


def default_config_dir() -> Path:
    """Default state directory: ``~/.snow-agent-dev`` in dev, ``~/.snow-agent`` in release."""
    dirname = DEV_CONFIG_DIRNAME if is_dev_runtime() else DEFAULT_CONFIG_DIRNAME
    return Path.home() / dirname


def resolve_config_dir(base_dir: str | Path | None = None) -> Path:
    """Resolve the active state directory: explicit arg > ``SNOW_AGENT_CONFIG_DIR`` > default."""
    if base_dir is not None:
        return Path(base_dir)
    env_dir = os.environ.get(CONFIG_DIR_ENV)
    if env_dir:
        return Path(env_dir)
    return default_config_dir()


def ensure_state_layout(base_dir: str | Path) -> None:
    """Create the state directory (owner-only) without touching any file."""
    directory = Path(base_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
RESERVED_HOST_NAMES = ("local",)

T = TypeVar("T")


@dataclass
class HostConfig:
    """One registered device: a pairing, or a legacy SSH record."""

    name: str
    transport: str  # "http" (paired) or "ssh" (legacy, read-only compatibility)
    address: str | None = None  # http://<ip>:<port> of the target's listener
    token: str | None = None  # pairing credential; never rendered to output
    ssh_destination: str | None = None

    def to_dict(self) -> dict[str, str]:
        """The public view; the credential is deliberately absent."""
        if self.transport == "http":
            return {
                "name": self.name,
                "transport": self.transport,
                "address": self.address or "",
            }
        return {
            "name": self.name,
            "transport": self.transport,
            "ssh_destination": self.ssh_destination or "",
        }


@dataclass
class CommandConfig:
    """One reusable executable registered on a host."""

    name: str
    host: str
    bin: str
    cwd: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "host": self.host, "bin": self.bin, "cwd": self.cwd}


@dataclass
class ConfigData:
    """Parsed configuration document."""

    schema_version: int
    hosts: list[HostConfig] = field(default_factory=list)
    commands: list[CommandConfig] = field(default_factory=list)


def _reject_name(kind: str, value: str) -> None:
    if not value or _CONTROL_RE.search(value) or _NAME_RE.match(value) is None:
        raise SnowError(
            f"invalid_{kind}_name",
            f"Invalid {kind} name {value!r}.",
            next_steps=(
                "Use 1-64 characters: letters, digits, '.', '_' or '-',"
                " starting with a letter or digit.",
            ),
        )


def validate_host_name(value: str) -> None:
    _reject_name("host", value)


def validate_command_name(value: str) -> None:
    _reject_name("command", value)


def validate_pairing_address(address: str) -> str:
    """Validate an ``http://<host>:<port>`` listener address; return it."""
    problem = None
    parts = urlsplit(address)
    if parts.scheme != "http" or not parts.hostname:
        problem = "it must look like http://192.168.1.10:8801"
    elif parts.port is None:
        problem = "it must carry an explicit port"
    elif parts.path not in ("", "/") or parts.query or parts.fragment or parts.username:
        problem = "it must be a bare origin without path, query or credentials"
    if problem is not None:
        raise SnowError(
            "invalid_pairing_address",
            f"Invalid pairing address {address!r}: {problem}.",
            next_steps=(
                "Use the http://<ip>:<port> address the target device printed"
                " when its daemon started.",
            ),
            details={"address": address},
        )
    return address


def validate_bin(value: str) -> None:
    if not value or value.startswith("-") or _CONTROL_RE.search(value):
        raise SnowError(
            "invalid_bin",
            f"Invalid executable {value!r}.",
            next_steps=(
                "Use a program name or an absolute path on the target host; "
                "it must not be empty or start with '-'.",
            ),
        )


def validate_cwd(value: str) -> None:
    if not value or not value.startswith("/") or _CONTROL_RE.search(value):
        raise SnowError(
            "invalid_cwd",
            f"Invalid working directory {value!r}.",
            next_steps=(
                "--cwd must be an absolute path on the target host, e.g. /Users/example/workspace.",
            ),
        )


class ConfigStore:
    """Reads and writes the user-level configuration document."""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self.base_dir = resolve_config_dir(base_dir)

    @property
    def config_path(self) -> Path:
        return self.base_dir / CONFIG_FILENAME

    # ---- low-level storage -------------------------------------------------

    def ensure_layout(self) -> None:
        """Create the config directory if needed and enforce owner-only access."""
        ensure_state_layout(self.base_dir)

    @contextmanager
    def _locked(self):
        self.ensure_layout()
        fd = os.open(self.base_dir / LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    @staticmethod
    def _host_payload(host: HostConfig) -> dict[str, Any]:
        """Full persistence form (includes the credential); unlike to_dict."""
        if host.transport == "http":
            return {
                "name": host.name,
                "transport": "http",
                "address": host.address,
                "token": host.token,
            }
        return {
            "name": host.name,
            "transport": "ssh",
            "ssh_destination": host.ssh_destination,
        }

    def _write(self, data: ConfigData) -> None:
        payload = json.dumps(
            {
                "schema_version": SCHEMA_VERSION,
                "hosts": [self._host_payload(host) for host in data.hosts],
                "commands": [cmd.to_dict() for cmd in data.commands],
            },
            indent=2,
            ensure_ascii=False,
        ) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=CONFIG_FILENAME + ".", suffix=".tmp", dir=self.base_dir
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.config_path)
            dir_fd = os.open(self.base_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _parse_host(self, raw_host: Any) -> HostConfig:
        try:
            transport = raw_host.get("transport", "ssh")
            if transport == "http":
                if not isinstance(raw_host.get("address"), str) or not isinstance(
                    raw_host.get("token"), str
                ):
                    raise KeyError("address/token")
                return HostConfig(
                    name=raw_host["name"],
                    transport="http",
                    address=raw_host["address"],
                    token=raw_host["token"],
                )
            if not isinstance(raw_host.get("ssh_destination"), str):
                raise KeyError("ssh_destination")
            return HostConfig(
                name=raw_host["name"],
                transport="ssh",
                ssh_destination=raw_host["ssh_destination"],
            )
        except (KeyError, TypeError, AttributeError) as err:
            raise self._corrupt("a host entry is malformed") from err

    def _parse(self, raw: bytes) -> ConfigData:
        try:
            doc = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as err:
            raise SnowError(
                "config_corrupt",
                f"The configuration file {self.config_path} is not valid JSON.",
                next_steps=(
                    "Inspect and repair the file, or remove it and run 'snow-agent init'.",
                ),
            ) from err
        if not isinstance(doc, dict) or not isinstance(doc.get("schema_version"), int):
            raise SnowError(
                "config_corrupt",
                f"The configuration file {self.config_path} has no valid schema_version.",
                next_steps=(
                    "Inspect and repair the file, or remove it and run 'snow-agent init'.",
                ),
            )
        version = doc["schema_version"]
        if version > SCHEMA_VERSION:
            raise SnowError(
                "config_version_too_new",
                f"The configuration uses schema version {version}; this build supports up to "
                f"{SCHEMA_VERSION}. Writing would break the file, so the operation was refused.",
                next_steps=(
                    "Run snow-agent from a build that supports this configuration schema.",
                ),
            )
        if version < 1:
            raise SnowError(
                "config_corrupt",
                f"The configuration uses unknown schema version {version}.",
                next_steps=(
                    "Inspect and repair the file, or remove it and run 'snow-agent init'.",
                ),
            )
        data = ConfigData(schema_version=version)
        for raw_host in self._typed_list(doc.get("hosts"), "hosts"):
            data.hosts.append(self._parse_host(raw_host))
        for raw_cmd in self._typed_list(doc.get("commands"), "commands"):
            try:
                data.commands.append(
                    CommandConfig(
                        name=raw_cmd["name"],
                        host=raw_cmd["host"],
                        bin=raw_cmd["bin"],
                        cwd=raw_cmd.get("cwd"),
                    )
                )
            except (KeyError, TypeError) as err:
                raise self._corrupt("a command entry is malformed") from err
        return data

    @staticmethod
    def _typed_list(value: object, field_name: str) -> list[Any]:
        if not isinstance(value, list):
            raise SnowError(
                "config_corrupt",
                f"The configuration field {field_name!r} must be a list.",
                next_steps=(
                    "Inspect and repair the file, or remove it and run 'snow-agent init'.",
                ),
            )
        return value

    def _corrupt(self, detail: str) -> SnowError:
        return SnowError(
            "config_corrupt",
            f"The configuration file {self.config_path} is corrupt: {detail}.",
            next_steps=("Inspect and repair the file, or remove it and run 'snow-agent init'.",),
        )

    def load(self) -> ConfigData:
        """Read the configuration; a missing file is an empty configuration."""
        self.ensure_layout()
        if not self.config_path.exists():
            return ConfigData(schema_version=SCHEMA_VERSION)
        return self._parse(self.config_path.read_bytes())

    def mutate(self, mutator: Callable[[ConfigData], T]) -> T:
        """Read-modify-write under the lock so concurrent writers never lose updates."""
        with self._locked():
            if self.config_path.exists():
                data = self._parse(self.config_path.read_bytes())
            else:
                data = ConfigData(schema_version=SCHEMA_VERSION)
            result = mutator(data)
            self._write(data)
            return result

    # ---- resource operations ----------------------------------------------

    def init(self) -> dict[str, Any]:
        """Create the configuration file if missing; never overwrites existing data."""
        with self._locked():
            created = not self.config_path.exists()
            if created:
                self._write(ConfigData(schema_version=SCHEMA_VERSION))
            return {
                "config_dir": str(self.base_dir),
                "config_file": str(self.config_path),
                "created": created,
                "schema_version": SCHEMA_VERSION,
            }

    def pair_host(
        self, name: str, address: str, token: str, *, paired_ip: str | None = None
    ) -> dict[str, Any]:
        """Save (or replace) the paired device ``name`` with its credential."""
        validate_host_name(name)
        if name in RESERVED_HOST_NAMES:
            raise SnowError(
                "reserved_host_name",
                "'local' is the built-in local execution target and cannot be registered.",
                next_steps=("Choose another alias; 'local' always works without registration.",),
            )
        validate_pairing_address(address)
        if not token or _CONTROL_RE.search(token):
            raise SnowError(
                "invalid_arguments",
                "The pairing credential is empty or malformed.",
                next_steps=("Pair again with 'snow-agent host pair'.",),
            )

        def op(data: ConfigData) -> dict[str, Any]:
            data.hosts = [host for host in data.hosts if host.name != name]
            host = HostConfig(name=name, transport="http", address=address, token=token)
            data.hosts.append(host)
            view = host.to_dict()
            if paired_ip is not None:
                view["paired_ip"] = paired_ip
            return view

        return self.mutate(op)

    def add_command(self, name: str, host: str, bin_path: str, cwd: str | None) -> dict[str, Any]:
        validate_command_name(name)
        validate_bin(bin_path)
        if cwd is not None:
            validate_cwd(cwd)

        def op(data: ConfigData) -> dict[str, Any]:
            if host != "local":
                raise SnowError(
                    "remote_exec_unsupported",
                    "Commands run on this device only; cross-device execution"
                    " was removed with the SSH transport.",
                    next_steps=(
                        "Register local commands with --host local.",
                        "For work on another device, delegate to it:"
                        " 'snow-agent delegate submit --host <paired-name> ...'.",
                    ),
                    details={"host": host},
                )
            if any(cmd.name == name for cmd in data.commands):
                raise SnowError(
                    "command_already_exists",
                    f"Command {name!r} already exists; the existing configuration was kept.",
                    next_steps=(
                        f"Inspect it with 'snow-agent command show {name}'.",
                        f"Replace it with 'snow-agent command remove {name}'"
                        " followed by 'snow-agent command add'.",
                    ),
                )
            cmd = CommandConfig(name=name, host=host, bin=bin_path, cwd=cwd)
            data.commands.append(cmd)
            return cmd.to_dict()

        return self.mutate(op)

    def remove_host(self, name: str) -> dict[str, Any]:
        def op(data: ConfigData) -> dict[str, Any]:
            referenced = [cmd.name for cmd in data.commands if cmd.host == name]
            if referenced:
                raise SnowError(
                    "host_in_use",
                    f"Host {name!r} is still referenced by {len(referenced)} command(s);"
                    " it was not removed.",
                    next_steps=(
                        "Remove or reassign the referencing commands first.",
                        "List them with 'snow-agent command list'.",
                    ),
                    details={"referenced_by": referenced},
                )
            found = [host for host in data.hosts if host.name == name]
            if not found:
                raise SnowError(
                    "host_not_found",
                    f"Host {name!r} is not registered.",
                    next_steps=("Run 'snow-agent host list' to see registered hosts.",),
                )
            data.hosts.remove(found[0])
            return {"removed": name}

        return self.mutate(op)

    def remove_command(self, name: str) -> dict[str, Any]:
        def op(data: ConfigData) -> dict[str, Any]:
            found = [cmd for cmd in data.commands if cmd.name == name]
            if not found:
                raise SnowError(
                    "command_not_found",
                    f"Command {name!r} is not registered.",
                    next_steps=("Run 'snow-agent command list' to see registered commands.",),
                )
            data.commands.remove(found[0])
            return {"removed": name}

        return self.mutate(op)

    def _find(self, items: list[T], name: str, code: str, label: str) -> T:
        for item in items:
            if item.name == name:  # type: ignore[union-attr]
                return item
        raise SnowError(
            code,
            f"{label} {name!r} is not registered.",
            next_steps=(f"Run 'snow-agent {label.lower()} list' to see registered entries.",),
        )

    def show_host(self, name: str) -> dict[str, Any]:
        host = self._find(self.load().hosts, name, "host_not_found", "Host")
        return host.to_dict()  # type: ignore[union-attr]

    def show_command(self, name: str) -> dict[str, Any]:
        cmd = self._find(self.load().commands, name, "command_not_found", "Command")
        return cmd.to_dict()  # type: ignore[union-attr]

    def list_hosts(self) -> list[dict[str, Any]]:
        return [host.to_dict() for host in self.load().hosts]

    def list_commands(self) -> list[dict[str, Any]]:
        return [cmd.to_dict() for cmd in self.load().commands]
