"""Read-only-first mobile Telegram remote control bridge for local coding agents."""

from __future__ import annotations

from typing import Any

__version__ = "1.0.0"


def register(ctx: Any) -> None:
    """Entrypoint for hermes-agent plugin loader."""
    from .hermes_plugin import register as _register

    _register(ctx)
