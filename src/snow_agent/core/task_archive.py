"""Terminal-task history archive under ``<config>/logs/tasks``.

The hot SQLite store keeps a bounded set of terminal tasks (see
``RETAINED_TERMINAL``); everything older is archived first to a per-task
directory with a versioned manifest and full row snapshots, then removed from
the hot tables. A small rebuildable index (``index.jsonl``) answers paged
listing, by-task-id and by-idempotency-key lookups without scanning archive
files. Publishing is staged and renamed atomically; the hot rows are removed
only after the archive is durably on disk, so every interruption leaves at
least one complete copy readable.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import shutil
from pathlib import Path
from typing import Any

from .errors import SnowError
from .task_store import TaskStore, now_iso

ARCHIVE_SCHEMA_VERSION = 1
RETAINED_TERMINAL = 20
MANIFEST_NAME = "manifest.json"
INDEX_NAME = "index.jsonl"
# Files that must never travel into an archive (credentials, live sockets).
_EXCLUDED_NAMES = {"task.sock"}
_SNAPSHOT_TABLES = ("attempts", "reports", "repos", "steps", "delivery_targets")


def archive_root(store: TaskStore) -> Path:
    return store.logs_dir / "tasks"


def index_path(store: TaskStore) -> Path:
    return archive_root(store) / INDEX_NAME


def task_archive_dir(store: TaskStore, task_id: str) -> Path:
    return archive_root(store) / task_id


def archived_steps(directory: Path) -> list[dict[str, Any]]:
    """Project raw SQLite step snapshots into the same shape as TaskStore.steps_for."""
    try:
        steps = json.loads((directory / "steps.json").read_text(encoding="utf-8"))
        for step in steps:
            if isinstance(step["detail"], str):
                step["detail"] = json.loads(step["detail"])
        return steps
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _write_protected(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def _copy_file_protected(src: Path, dst: Path) -> None:
    _write_protected(dst, src.read_bytes())


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _MaintenanceLock:
    """Cross-process lock so only one maintenance pass archives at a time."""

    def __init__(self, store: TaskStore) -> None:
        self.path = archive_root(store) / ".maintenance.lock"
        self._fd: int | None = None

    def __enter__(self) -> _MaintenanceLock:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)


# ---- index ---------------------------------------------------------------------


def read_index(store: TaskStore) -> list[dict[str, Any]]:
    """Index entries, newest seq first (insertion order is irrelevant)."""
    try:
        text = index_path(store).read_text(encoding="utf-8")
    except OSError:
        return []
    entries = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # a torn tail line is rebuilt on the next write
        if isinstance(entry, dict) and entry.get("task_id"):
            entries.append(entry)
    entries.sort(key=lambda item: item.get("seq") or 0, reverse=True)
    return entries


def rebuild_index(store: TaskStore) -> list[dict[str, Any]]:
    """Scan manifests and rebuild the index; used when the index is missing."""
    entries: dict[str, dict[str, Any]] = {}
    root = archive_root(store)
    if root.is_dir():
        for child in sorted(root.iterdir()):
            manifest = child / MANIFEST_NAME
            if not child.is_dir() or child.name.startswith(".") or not manifest.is_file():
                continue
            try:
                entry = _index_entry_from_manifest(json.loads(manifest.read_text("utf-8")))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            entries[entry["task_id"]] = entry
    ordered = sorted(entries.values(), key=lambda item: item["seq"], reverse=True)
    _rewrite_index(store, ordered)
    return ordered


def _index_entry_from_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": manifest["task_id"],
        "seq": int(manifest["seq"]),
        "state": manifest.get("state"),
        "stage": manifest.get("stage"),
        "project": manifest.get("project"),
        "agent": manifest.get("agent"),
        "workflow": manifest.get("workflow"),
        "started_at": manifest.get("started_at"),
        "terminal_at": manifest.get("terminal_at"),
        "title": manifest.get("title"),
        "source_path": manifest.get("source_path"),
        "archived_at": manifest.get("archived_at"),
    }


def _rewrite_index(store: TaskStore, entries: list[dict[str, Any]]) -> None:
    root = archive_root(store)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    payload = "".join(
        json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries
    )
    staging = root / f".index-{os.getpid()}-{secrets.token_hex(4)}"
    _write_protected(staging, payload.encode("utf-8"))
    os.replace(staging, index_path(store))
    _fsync_dir(root)


def _append_index(store: TaskStore, entry: dict[str, Any]) -> None:
    if any(item["task_id"] == entry["task_id"] for item in read_index(store)):
        return
    root = archive_root(store)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(index_path(store), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _drop_index(store: TaskStore, task_id: str) -> None:
    entries = [item for item in read_index(store) if item["task_id"] != task_id]
    _rewrite_index(store, entries)


# ---- archiving -----------------------------------------------------------------


def _snapshot_rows(store: TaskStore, task_id: str, archive_dir: Path) -> dict[str, Any]:
    with store.connect() as conn:
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE task_id=?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise SnowError(
                "task_not_found", f"Task {task_id!r} is no longer in the hot store."
            )
        task = dict(task_row)
        tables = {
            table: [dict(row) for row in conn.execute(
                f"SELECT * FROM {table} WHERE task_id=? ORDER BY rowid", (task_id,)
            ).fetchall()]
            for table in _SNAPSHOT_TABLES
        }
        request = conn.execute(
            "SELECT key, fingerprint, created_at FROM requests WHERE task_id=?",
            (task_id,),
        ).fetchone()
    # Hot-absolute paths must not dangle once the task directory is recycled:
    # evidence and input references become archive-relative.
    task["input_path"] = "input.md" if (archive_dir / "input.md").exists() else None
    for report in tables["reports"]:
        evidence = Path(report["evidence_path"])
        report["evidence_path"] = evidence.name
    return {"task": task, **tables, "request": dict(request) if request else None}


def archive_task(store: TaskStore, task: dict[str, Any]) -> Path:
    """Archive one terminal task durably, then remove it from the hot store.

    Idempotent: an already-published archive is only cleaned up on the hot
    side. Raises nothing on success; the caller re-checks the hot state.
    """
    task_id = task["task_id"]
    root = archive_root(store)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    final_dir = task_archive_dir(store, task_id)
    manifest_path = final_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        staging = root / f".staging-{os.getpid()}-{secrets.token_hex(4)}"
        staging.mkdir(parents=True, mode=0o700)
        try:
            task_dir = store.task_dir(task_id)
            if task_dir.is_dir():
                for src in sorted(task_dir.rglob("*")):
                    rel = src.relative_to(task_dir)
                    if any(part in _EXCLUDED_NAMES for part in rel.parts):
                        continue
                    dst = staging / rel
                    if src.is_dir():
                        dst.mkdir(parents=True, exist_ok=True, mode=0o700)
                        continue
                    if src.is_file() and not src.is_symlink():
                        dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        _copy_file_protected(src, dst)
            snapshot = _snapshot_rows(store, task_id, staging)
            for name in ("task", *_SNAPSHOT_TABLES):
                _write_protected(
                    staging / f"{name}.json",
                    json.dumps(snapshot[name], ensure_ascii=False, indent=2).encode("utf-8"),
                )
            _write_protected(
                staging / "request.json",
                json.dumps(snapshot["request"], ensure_ascii=False).encode("utf-8"),
            )
            manifest = {
                "schema_version": ARCHIVE_SCHEMA_VERSION,
                "task_id": task_id,
                "seq": task["seq"],
                "queue_seq": task.get("queue_seq", task["seq"]),
                "project": task["project_key"],
                "agent": task["agent"],
                "workflow": task["workflow"],
                "state": task["state"],
                "stage": task["stage"],
                "session_id": task.get("session_id"),
                "started_at": task.get("started_at"),
                "terminal_at": task.get("terminal_at") or task.get("updated_at"),
                "title": task.get("title"),
                "source_path": task.get("source_path"),
                "created_at": task.get("created_at"),
                "archived_at": now_iso(),
                "request": (
                    {"key": snapshot["request"]["key"],
                     "fingerprint": snapshot["request"]["fingerprint"]}
                    if snapshot["request"]
                    else None
                ),
            }
            _write_protected(
                staging / MANIFEST_NAME,
                json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            _fsync_dir(staging)
            os.rename(staging, final_dir)
            _fsync_dir(root)
        finally:
            shutil.rmtree(
                root / staging.name, ignore_errors=True
            ) if staging.exists() else None
    worker_log = store.logs_dir / f"worker-{task_id}.log"
    if worker_log.is_file():
        try:
            os.replace(worker_log, final_dir / "worker.log")
        except OSError:
            pass
    _append_index(store, _index_entry_from_manifest(_read_manifest(final_dir)))
    store.remove_task_rows(task_id, tombstone_request=False)
    store.remove_task_dir(task_id)
    return final_dir


def _read_manifest(directory: Path) -> dict[str, Any]:
    manifest = json.loads((directory / MANIFEST_NAME).read_text(encoding="utf-8"))
    if int(manifest.get("schema_version") or 0) > ARCHIVE_SCHEMA_VERSION:
        raise SnowError(
            "archive_version_too_new",
            f"The archive of {manifest.get('task_id')!r} uses a newer manifest version.",
            next_steps=("Upgrade snow-agent to read this archive.",),
        )
    return manifest


def find_archived(store: TaskStore, task_id: str) -> dict[str, Any] | None:
    """The manifest of one archived task, or None."""
    manifest_path = task_archive_dir(store, task_id) / MANIFEST_NAME
    if not manifest_path.is_file():
        return None
    try:
        return _read_manifest(task_archive_dir(store, task_id))
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def find_archived_by_request(
    store: TaskStore, key: str, fingerprint: str
) -> dict[str, Any] | None | str:
    """Match an idempotency key against the archive.

    Returns the manifest on a fingerprint match, ``"conflict"`` when the key
    exists with a different fingerprint, and None when the key is unknown.
    """
    for entry in read_index(store):
        manifest = find_archived(store, entry["task_id"])
        if manifest and manifest.get("request", {}).get("key") == key:
            if manifest["request"].get("fingerprint") == fingerprint:
                return manifest
            return "conflict"
    return None


def cancel_archived(store: TaskStore, task_id: str) -> dict[str, Any] | None:
    """Cancel an archived completed task in place; cancelled stays idempotent."""
    directory = task_archive_dir(store, task_id)
    if not (directory / MANIFEST_NAME).is_file():
        return None
    manifest = _read_manifest(directory)
    if manifest["state"] == "cancelled":
        return manifest
    if manifest["state"] != "completed":
        raise SnowError(
            "invalid_task_state",
            f"Archived task {task_id} is {manifest['state']}; only archived"
            " completed tasks can be cancelled.",
            next_steps=(f"Inspect the archive under {directory}.",),
        )
    manifest["state"] = "cancelled"
    manifest["cancelled_at"] = now_iso()  # fact record only; ordering keeps terminal_at
    staging = directory.parent / f".staging-{os.getpid()}-{secrets.token_hex(4)}"
    staging.mkdir(parents=True, mode=0o700)
    try:
        _write_protected(
            staging / MANIFEST_NAME,
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        os.replace(staging / MANIFEST_NAME, directory / MANIFEST_NAME)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    entries = read_index(store)
    for entry in entries:
        if entry["task_id"] == task_id:
            entry["state"] = "cancelled"
    _rewrite_index(store, entries)
    return manifest


def delete_archived(store: TaskStore, task_id: str) -> bool:
    """Remove one archive directory and its index entry."""
    directory = task_archive_dir(store, task_id)
    existed = directory.is_dir()
    manifest = find_archived(store, task_id)
    shutil.rmtree(directory, ignore_errors=True)
    _drop_index(store, task_id)
    if manifest and manifest.get("request", {}).get("key"):
        with store.connect() as conn:
            conn.execute(
                "INSERT INTO request_tombstones(key, fingerprint, task_id, created_at)"
                " VALUES(?,?,?,?) ON CONFLICT(key) DO NOTHING",
                (
                    manifest["request"]["key"],
                    manifest["request"]["fingerprint"],
                    task_id,
                    now_iso(),
                ),
            )
    return existed


def maintain_retention(store: TaskStore) -> dict[str, Any]:
    """Archive terminal history beyond the retention window (idempotent)."""
    archived: list[str] = []
    errors: list[dict[str, Any]] = []
    with _MaintenanceLock(store):
        if not index_path(store).exists() and archive_root(store).is_dir():
            rebuild_index(store)
        for task in store.terminal_overflow(RETAINED_TERMINAL):
            try:
                archive_task(store, task)
                archived.append(task["task_id"])
            except SnowError as err:
                errors.append({"task_id": task["task_id"], "code": err.code})
                continue  # hot data stays readable; the next pass retries
            except OSError as err:
                errors.append(
                    {"task_id": task["task_id"], "code": "archive_io_error",
                     "message": str(err)[:200]}
                )
                continue
        _cleanup_staging(store)
        _cleanup_archived_task_dirs(store)
    return {"archived": archived, "errors": errors}


def _cleanup_archived_task_dirs(store: TaskStore) -> None:
    """Remove hot task directories whose rows are already gone.

    Rows are only removed by archiving (dir removed right after) and deletion
    (same), so a leftover directory without rows is the debris of an
    interrupted cleanup; rows always exist before a directory is created.
    """
    if not store.tasks_root.is_dir():
        return
    for child in store.tasks_root.iterdir():
        if not child.is_dir() or child.name.startswith("."):
            continue
        if store.find_task(child.name) is None:
            shutil.rmtree(child, ignore_errors=True)


def _cleanup_staging(store: TaskStore) -> None:
    """Remove staging leftovers from interrupted publishes (never finals)."""
    root = archive_root(store)
    if not root.is_dir():
        return
    for child in root.iterdir():
        if child.name.startswith(".staging-") or child.name.startswith(".index-"):
            shutil.rmtree(child, ignore_errors=True)


def archived_count(store: TaskStore) -> int:
    return len(read_index(store))


def max_archived_seq(store: TaskStore) -> int:
    """The newest archived seq (0 when the archive is empty or unreadable)."""
    entries = read_index(store)
    if not entries and archive_root(store).is_dir():
        entries = rebuild_index(store)
    return max(
        (entry["seq"] for entry in entries if isinstance(entry.get("seq"), int)),
        default=0,
    )


# ---- archived listing and views --------------------------------------------------


def page_archived(
    store: TaskStore,
    *,
    project_key: str | None = None,
    limit: int,
    top_seq: int | None = None,
    last_seq: int | None = None,
) -> list[dict[str, Any]]:
    """Bounded archived listing from the index, newest seq first."""
    entries = read_index(store)
    if not entries and archive_root(store).is_dir():
        entries = rebuild_index(store)
    entries = [item for item in entries if isinstance(item.get("seq"), int)]
    entries.sort(key=lambda item: item["seq"], reverse=True)
    result = []
    for entry in entries:
        seq = entry["seq"]
        if top_seq is not None and seq > top_seq:
            continue
        if last_seq is not None and seq >= last_seq:
            continue
        if project_key is not None and entry.get("project") != project_key:
            continue
        result.append(entry)
        if len(result) > limit:
            break
    return result[: limit + 1]
