"""Materialize private offline Mermaid previews, shared by live and replayed answers."""

from __future__ import annotations

import hashlib
import html
import tempfile
from pathlib import Path

from ...core.config import resolve_config_dir

_ASSETS = Path(__file__).with_name("diagram_assets")


def _publish(path: Path, data: bytes) -> None:
    if not path.is_symlink() and path.is_file() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def preview_uri(source: str) -> str | None:
    """Keep the raw fence usable if the cache or packaged resources are unavailable."""
    try:
        root = resolve_config_dir().absolute() / "diagrams"
        assets = root / "assets"
        for directory in (root, assets):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if directory.is_symlink():
                return None
        for name in (
            "viewer.js",
            "viewer.css",
            "snow.svg",
            "vendor/mermaid.min.js",
            "vendor/mermaid.LICENSE",
        ):
            resource = _ASSETS / name
            _publish(assets / resource.name, resource.read_bytes())
        template = (_ASSETS / "viewer.html").read_text(encoding="utf-8")
        page = template.replace("{{source}}", html.escape(source, quote=False))
        key = hashlib.sha256(source.encode()).hexdigest()[:16]
        target = root / f"{key}.html"
        _publish(target, page.encode())
        return target.as_uri()
    except (OSError, ValueError):
        return None
