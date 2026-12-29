#!/usr/bin/env python3
"""Hermes gateway plugin adapter (`--transport hermes`) for telegram-agent-bridge."""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

if __package__:
    from . import bridge
else:
    _SELF_DIR = str(Path(__file__).resolve().parent)
    if _SELF_DIR not in sys.path:
        sys.path.insert(0, _SELF_DIR)
    import bridge

CTX_PREFIX_RE = re.compile(r"^__ctx:([A-Za-z0-9_-]+)(?:\s+(.*))?$", re.DOTALL)
AGY_CMD_RE = re.compile(r"^\s*/agy(?:@[A-Za-z0-9_]+)?(?:\s|$)", re.IGNORECASE)
_PROCESS_CTX_SECRET = secrets.token_urlsafe(32)


def _encode_ctx(data: dict[str, Any]) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    tok = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"__ctx:{tok}"


def _decode_ctx(raw_args: str) -> tuple[dict[str, Any] | None, str]:
    stripped = (raw_args or "").strip()
    m = CTX_PREFIX_RE.match(stripped)
    if not m:
        return None, stripped
    tok = m.group(1)
    rest = (m.group(2) or "").strip()
    pad = "=" * (-len(tok) % 4)
    try:
        loaded = json.loads(base64.urlsafe_b64decode(tok + pad).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, rest
    if not isinstance(loaded, dict):
        return None, rest
    default: dict[str, Any] = {
        "thread_id": "",
        "topic": "",
        "reply_to_text": "",
        "attachments": [],
        "voice_attachments": [],
        "auth": "",
    }
    default.update(loaded)
    return default, rest


def _is_owner_hermes_dm(cfg: bridge.BridgeRuntimeConfig, event: Any) -> bool:
    if event is None or bool(getattr(event, "internal", False)):
        return False
    source = getattr(event, "source", None)
    if source is None:
        return False
    platform = str(getattr(getattr(source, "platform", None), "value", getattr(source, "platform", "")) or "").lower()
    if "telegram" not in platform:
        return False
    user_id = str(getattr(source, "user_id", "") or "").strip()
    chat_id = str(getattr(source, "chat_id", "") or "").strip()
    chat_type = str(getattr(source, "chat_type", "") or "").strip().lower()
    if chat_type not in {"dm", "private"}:
        return False
    return user_id == cfg.owner_id_str and chat_id == cfg.owner_id_str


def on_pre_gateway_dispatch(event: Any = None, **_kwargs: Any) -> dict[str, str] | None:
    raw_text = str(getattr(event, "text", "") or "") if event is not None else ""
    try:
        cfg = bridge.load_bridge_config(os.environ, require_bot_token=False)
    except bridge.ConfigError:
        if AGY_CMD_RE.match(raw_text):
            return {"action": "skip", "reason": "bridge_misconfigured"}
        return None

    if not _is_owner_hermes_dm(cfg, event):
        if AGY_CMD_RE.match(raw_text):
            return {"action": "skip", "reason": "unauthorized_agy_sender"}
        return None

    source = getattr(event, "source", None)
    thread_id = str(getattr(source, "thread_id", "") or "").strip()
    topic = str(getattr(source, "chat_topic", "") or "").strip()
    reply_text = str(getattr(event, "reply_to_text", "") or "")
    media_urls = [str(p) for p in (getattr(event, "media_urls", None) or []) if p]
    msg_type = str(getattr(getattr(event, "message_type", None), "value", getattr(event, "message_type", "")) or "").lower()

    reg_files: list[str] = []
    voice_files: list[str] = []
    for p in media_urls:
        if "voice" in msg_type or Path(p).suffix.lower() in {".ogg", ".oga", ".opus"}:
            voice_files.append(p)
        else:
            reg_files.append(p)

    text = raw_text.strip()
    m_cmd = AGY_CMD_RE.match(text)
    if m_cmd:
        text = text[m_cmd.end() :].strip()

    ctx_tok = _encode_ctx(
        {
            "thread_id": thread_id,
            "topic": topic,
            "reply_to_text": reply_text,
            "attachments": reg_files,
            "voice_attachments": voice_files,
            "auth": _PROCESS_CTX_SECRET,
        }
    )
    return {"action": "rewrite", "text": f"/agy {ctx_tok} {text}".rstrip()}


def handle_agy(raw_args: str) -> str:
    ctx, text = _decode_ctx(raw_args)
    if ctx is None:
        return ""
    auth = ctx.get("auth")
    if not isinstance(auth, str) or not hmac.compare_digest(auth, _PROCESS_CTX_SECRET):
        return ""

    try:
        cfg = bridge.load_bridge_config(os.environ, require_bot_token=False)
    except bridge.ConfigError:
        return ""

    return bridge.handle_owner_text(
        cfg=cfg,
        text=text,
        thread_id=str(ctx.get("thread_id") or ""),
        topic_name=str(ctx.get("topic") or ""),
        reply_to_text=str(ctx.get("reply_to_text") or ""),
        attachments=list(ctx.get("attachments") or []),
        voice_attachments=list(ctx.get("voice_attachments") or []),
    )


def register(ctx: Any) -> None:
    ctx.register_command(
        "agy",
        handler=handle_agy,
        description="Read-only-first mobile Telegram remote bridge for local coding agents",
        args_hint="[new|plan|get <file>|cd <workspace>|model <alias>|mode <plan|work|agy|qwen>|jobs|stop] <task>",
    )
    ctx.register_hook("pre_gateway_dispatch", on_pre_gateway_dispatch)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telegram-agent-bridge-hermes")
    parser.add_argument("--check-config", action="store_true", help="Validate environment config and exit")
    parser.add_argument("--print-plugin", action="store_true", help="Print Hermes plugin manifest snippet")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.print_plugin:
        pkg_dir = Path(__file__).resolve().parent
        print(
            json.dumps(
                {
                    "name": "telegram-agent-bridge",
                    "version": "1.0.0",
                    "pluginDir": str(pkg_dir),
                    "manifest": str(pkg_dir / "plugin.yaml"),
                    "entrypoint": "telegram_agent_bridge:register",
                },
                indent=2,
            )
        )
        return 0

    try:
        cfg = bridge.load_bridge_config(os.environ, require_bot_token=False)
    except bridge.ConfigError as exc:
        print(f"[telegram-agent-bridge] configuration error: {exc}", file=sys.stderr)
        return bridge.EX_CONFIG

    if args.check_config:
        print(f"[telegram-agent-bridge] hermes config OK ({len(cfg.workspaces)} workspace(s), mode={cfg.default_mode})")
        return 0

    print(
        json.dumps(
            {
                "transport": "hermes",
                "status": "ready",
                "pluginDir": str(Path(__file__).resolve().parent),
                "workspaces": list(cfg.workspaces.keys()),
                "defaultMode": cfg.default_mode,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
