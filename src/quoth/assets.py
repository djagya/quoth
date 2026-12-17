"""Synthetic eval assets: the checkout's eval/ directory, or the copy packaged in the wheel."""
from __future__ import annotations

from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent


def eval_dir() -> Path:
    # Source checkout: <repo>/src/quoth -> <repo>/eval. Installed wheel: quoth/_eval.
    checkout = _PACKAGE.parents[1] / "eval"
    if (checkout / "models-manifest.json").is_file():
        return checkout
    return _PACKAGE / "_eval"


def eval_path(name: str) -> Path:
    return eval_dir() / name


def hermes_plugin_dir() -> Path:
    """The Hermes "Quoth" provider package: checkout hermes_plugin/ or the wheel copy."""
    checkout = _PACKAGE.parents[1] / "hermes_plugin" / "quoth"
    if (checkout / "plugin.yaml").is_file():
        return checkout
    return _PACKAGE / "_hermes_plugin" / "quoth"


def memory_page_dir() -> Path:
    """The memory page (index.html, boot.js, control.css) that quoth.control serves:
    checkout web/memory-page/ or the wheel copy."""
    checkout = _PACKAGE.parents[1] / "web" / "memory-page"
    if (checkout / "index.html").is_file():
        return checkout
    return _PACKAGE / "_memory_page"
