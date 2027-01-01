"""Run workspace searches with a deadline and page their results through Read."""

from __future__ import annotations

import contextlib
import json
import os
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, Protocol

from .agent_tool_cancel import tool_cancelled
from .agent_tool_schemas import ToolFailure
from .runtime_exec import module_command

SEARCH_TIMEOUT_SECONDS = 30
_DIRECTORY = "search-results"
_WORKER = "snow_agent.core.agent_search_worker"
_OFFSET = struct.Struct("<Q")


class HistoryView(Protocol):
    """The projected history shared by Read and the search worker."""

    def lines(self, target: Path, message_line: int) -> Iterator[str] | None: ...

    def search_scope(self) -> tuple[str, str, int]: ...


def listing_bytes(path: str) -> int:
    return len(path.encode("utf-8", errors="replace")) + 1


def match_bytes(number: int, text: str) -> int:
    return len(f"  Line {number}: {text}\n".encode())


def open_result_page(
    config_dir: Path, target: Path, first: int
) -> tuple[BinaryIO, int] | None:
    """Seek to a saved result's 1-based line without walking its earlier pages."""
    if target.parent != config_dir / _DIRECTORY or target.suffix != ".txt":
        return None
    try:
        with target.with_suffix(".idx").open("rb") as index:
            footer = 2 * _OFFSET.size
            index.seek(-footer, 2)
            rows = index.tell() // _OFFSET.size
            size, = _OFFSET.unpack(index.read(_OFFSET.size))
            mtime, = _OFFSET.unpack(index.read(_OFFSET.size))
            handle = target.open("rb")
            try:
                file_stat = os.fstat(handle.fileno())
                if size != file_stat.st_size or mtime != file_stat.st_mtime_ns:
                    handle.close()
                    return None
                skipped = min(first - 1, rows)
                offset = size
                if skipped < rows:
                    index.seek(skipped * _OFFSET.size)
                    offset, = _OFFSET.unpack(index.read(_OFFSET.size))
                handle.seek(offset)
                return handle, skipped
            except BaseException:
                handle.close()
                raise
    except (OSError, struct.error):
        return None


def run_search(
    request: dict[str, Any], config_dir: Path, *, max_entries: int, max_bytes: int,
    timeout: float,
) -> dict[str, Any]:
    """Keep draining found rows until the worker exits or can be stopped."""
    if tool_cancelled():
        raise ToolFailure("cancelled", "Search stopped.")
    deadline = time.monotonic() + timeout
    with _Results(config_dir, max_entries, max_bytes) as results, tempfile.TemporaryFile() as args:
        payload = {**request, "output_directory": str(results.directory)}
        args.write(json.dumps(payload).encode())
        args.seek(0)
        with subprocess.Popen(
            module_command(_WORKER), stdin=args, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            drain = threading.Thread(target=results.consume, args=(process.stdout,))
            drain.start()
            timed_out = False
            try:
                while process.poll() is None:
                    if tool_cancelled():
                        raise ToolFailure("cancelled", "Search stopped.")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    try:
                        process.wait(timeout=min(0.05, remaining))
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    process.kill()
                process.wait()
                drain.join()
            if tool_cancelled():
                raise ToolFailure("cancelled", "Search stopped.")
            if results.failure is not None:
                raise results.failure
            if process.returncode and not timed_out:
                raise ToolFailure("search_failed", "The search process could not finish.")
        return results.finish(request["kind"], timed_out, timeout)


class _Results:
    """A bounded inline page and, on overflow, a line-indexed UTF-8 result file."""

    def __init__(self, config_dir: Path, max_entries: int, max_bytes: int) -> None:
        self.directory = config_dir / _DIRECTORY
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self.rows: list[str | dict[str, Any]] = []
        self.page_bytes = 0
        self.count = 0
        self.previous_path = None
        self.checkpoint = (0, 0, 0, 0)
        self.failure: ToolFailure | None = None
        self.path: Path | None = None
        self.data: BinaryIO | None = None
        self.index: BinaryIO | None = None
        self.save_failed = False
        self.published = False

    def __enter__(self) -> _Results:
        return self

    def __exit__(self, *_exc: Any) -> None:
        if not self.published:
            self._remove_files()

    def _remove_files(self) -> None:
        if self.path is not None:
            files = ((self.data, self.path), (self.index, self.path.with_suffix(".idx")))
            for handle, path in files:
                if handle is not None:
                    with contextlib.suppress(OSError):
                        handle.close()
                    with contextlib.suppress(OSError):
                        path.unlink()
        self.data = self.index = self.path = None

    def consume(self, stream: BinaryIO) -> None:
        try:
            for line in stream:
                if not line.endswith(b"\n"):
                    break  # termination can interrupt the last worker record
                action, *record = json.loads(line)
                if action == "row":
                    self._append(*record)
                elif action == "discard":
                    self._discard(*record)
                elif action == "error":
                    self.failure = ToolFailure(*record)
        except (OSError, ValueError):
            self.failure = ToolFailure("search_failed", "Could not read the search results.")

    def _append(self, path: str, number: int | None = None, text: str = "") -> None:
        if self.previous_path != path:
            self.checkpoint = (
                self.count, len(self.rows), self.page_bytes, self.data.tell() if self.data else 0,
            )
        cost = listing_bytes(path)
        row: str | dict[str, Any] = path
        if number is not None:
            cost = match_bytes(number, text)
            if self.previous_path != path:
                cost += listing_bytes(path + ":")
            row = {"path": path, "line": number, "text": text}
        self.previous_path = path
        self.count += 1
        if len(self.rows) == self.count - 1 and (
            len(self.rows) < self.max_entries and self.page_bytes + cost <= self.max_bytes
        ):
            self.page_bytes += cost
            self.rows.append(row)
            return
        if self.save_failed:
            return
        try:
            if self.data is None:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.data = tempfile.NamedTemporaryFile(
                    mode="w+b", prefix="search-", suffix=".txt", dir=self.directory, delete=False,
                )
                self.path = Path(self.data.name)
                self.index = self.path.with_suffix(".idx").open("xb")
                for old in self.rows:
                    self._save_row(old)
            self._save_row(row)
        except OSError:
            self.save_failed = True
            self._remove_files()

    def _save_row(self, row: str | dict[str, Any]) -> None:
        assert self.data is not None and self.index is not None
        path = row if isinstance(row, str) else row["path"]
        if any(char in path for char in ("\n", "\r", "\t", "\\")):
            path = json.dumps(path, ensure_ascii=False)
        line = path if isinstance(row, str) else f"{path}:{row['line']}: {row['text']}"
        self.index.write(_OFFSET.pack(self.data.tell()))
        self.data.write((line + "\n").encode("utf-8", errors="backslashreplace"))

    def _discard(self, path: str) -> None:
        """Roll back hits from a file discovered to be invalid UTF-8."""
        if path != self.previous_path:
            return
        self.count, rows, self.page_bytes, position = self.checkpoint
        del self.rows[rows:]
        self.previous_path = None
        if self.data is None or self.index is None:
            return
        if self.count == rows:
            self._remove_files()
        else:
            self.data.truncate(position)
            self.data.seek(position)
            self.index.truncate(self.count * _OFFSET.size)
            self.index.seek(0, 2)

    def finish(self, kind: str, timed_out: bool, timeout: float) -> dict[str, Any]:
        notes = []
        if timed_out:
            notes.append(
                f"Search timed out after {timeout:g} seconds. Narrow the search and retry."
            )
        more_results = self.count > len(self.rows)
        data: dict[str, Any] = {"truncated": timed_out or more_results}
        if data["truncated"]:
            data.update(
                search_complete=not timed_out, timed_out=timed_out, total_results=self.count,
            )
        if kind == "glob":
            data["paths"] = self.rows
        else:
            data["files"] = self.rows if kind == "files" else []
            data["matches"] = self.rows if kind == "content" else []
        if more_results:
            if self.data is not None and self.index is not None:
                try:
                    self.data.close()
                    file_stat = self.path.stat()
                    self.index.write(_OFFSET.pack(file_stat.st_size))
                    self.index.write(_OFFSET.pack(file_stat.st_mtime_ns))
                    self.index.close()
                except OSError:
                    self._remove_files()
                else:
                    self.published = True
            if self.published:
                data["saved_path"] = str(self.path)
                data["next"] = len(self.rows) + 1
            else:
                notes.append(
                    "Could not save the remaining search results. Narrow the search and retry."
                )
        if notes:
            data["note"] = " ".join(notes)
        return data
