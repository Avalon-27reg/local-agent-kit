#!/usr/bin/env python3
"""Zero-dependency standalone Telegram long-poller using Python stdlib urllib.request.

Invariants:
  - Acquires single-instance `poller.lock` (`fcntl.flock` `LOCK_EX | LOCK_NB`) in `STATE_DIR`
    BEFORE any `getUpdates` network call (`exit 1` if already locked).
  - Fail-closed startup validation (`exit 78`) on invalid `OWNER_TELEGRAM_ID`, missing
    `TELEGRAM_BOT_TOKEN`, or missing/dangerous `ALLOWED_WORKSPACES`.
  - Persists `last_update_id` under `state.lock` BEFORE spawning jobs.
  - Masks bot tokens in all logs and exception messages (`<bot_id>:[REDACTED]`).
  - Ignores `edited_message`, non-private chats, bots, and unauthorized sender IDs.
  - Honors `HTTP 429 Retry-After`, exits `78` on `HTTP 409 Conflict`, and enforces a `<= 20 MiB`
    ceiling on `getFile` metadata and streaming downloads (`20 MiB + 1` byte cutoff).
"""

from __future__ import annotations

import argparse
import fcntl
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

if __package__:
    from . import bridge
else:
    _SELF_DIR = str(Path(__file__).resolve().parent)
    if _SELF_DIR not in sys.path:
        sys.path.insert(0, _SELF_DIR)
    import bridge

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
VOICE_EXTENSIONS = {".ogg", ".oga", ".opus", ".mp3", ".wav", ".m4a"}


class PollerConflictExit(SystemExit):
    """Raised on Telegram HTTP 409 Conflict to stop systemd restarts with exit 78."""


class MediaTooLargeError(ValueError):
    """Raised when a Telegram attachment exceeds the 20 MiB download ceiling."""


def compute_poll_socket_timeout(poll_timeout_sec: int) -> float:
    return float(poll_timeout_sec) + 15.0


def acquire_poller_lock(state_dir: Path):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "poller.lock"
    fp = open(lock_path, "a+", encoding="utf-8")
    try:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fp.close()
        return None
    fp.seek(0)
    fp.truncate()
    fp.write(f"{os.getpid()}\n")
    fp.flush()
    return fp


def is_authorized_owner_message(cfg: bridge.BridgeRuntimeConfig, msg: dict[str, Any]) -> bool:
    chat = msg.get("chat")
    sender = msg.get("from")
    if not isinstance(chat, dict) or not isinstance(sender, dict):
        return False
    if chat.get("type") != "private":
        return False
    if bool(sender.get("is_bot", False)):
        return False
    return chat.get("id") == cfg.owner_id and sender.get("id") == cfg.owner_id


def download_telegram_media(
    cfg: bridge.BridgeRuntimeConfig,
    file_id: str,
    default_suffix: str = ".bin",
    api_caller: Callable[..., dict[str, Any]] | None = None,
) -> Path:
    caller = api_caller or bridge.telegram_api_json
    meta_resp = caller(cfg, "getFile", {"file_id": file_id}, 20.0)
    result = meta_resp.get("result") or {}
    declared_size = int(result.get("file_size") or 0)
    if declared_size > MAX_DOWNLOAD_BYTES:
        raise MediaTooLargeError(f"Telegram file_size ({declared_size} bytes) exceeds 20 MiB limit")

    remote_path = str(result.get("file_path") or "").lstrip("/")
    if not remote_path:
        raise RuntimeError("Telegram getFile returned an empty file_path")

    ext = Path(remote_path).suffix
    if not ext or len(ext) > 10:
        ext = default_suffix

    inbox_dir = cfg.state_dir / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    tmp_dst = inbox_dir / f".dl_{os.getpid()}_{int(time.time() * 1000)}{ext}"
    final_dst = inbox_dir / f"{int(time.time() * 1000)}_{Path(remote_path).name or ('media' + ext)}"

    file_url = f"{cfg.api_base}/file/bot{cfg.bot_token}/{remote_path}"
    req = urllib.request.Request(file_url, method="GET")
    total_written = 0
    try:
        with urllib.request.urlopen(req, timeout=60.0) as resp, open(tmp_dst, "wb") as out_fp:
            cl_hdr = resp.headers.get("Content-Length") if resp.headers else None
            if cl_hdr and cl_hdr.strip().isdigit() and int(cl_hdr.strip()) > MAX_DOWNLOAD_BYTES:
                raise MediaTooLargeError("HTTP Content-Length exceeds 20 MiB limit")
            while True:
                remaining_allowance = (MAX_DOWNLOAD_BYTES + 1) - total_written
                chunk = resp.read(min(65536, max(1, remaining_allowance)))
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_DOWNLOAD_BYTES:
                    raise MediaTooLargeError("Streaming download exceeded 20 MiB limit")
                out_fp.write(chunk)
        tmp_dst.replace(final_dst)
        return final_dst
    except MediaTooLargeError:
        tmp_dst.unlink(missing_ok=True)
        raise
    except Exception as exc:
        tmp_dst.unlink(missing_ok=True)
        raise RuntimeError(bridge.mask_token(f"Media download failed: {exc}", cfg.bot_token)) from None


def _extract_and_download_attachments(
    cfg: bridge.BridgeRuntimeConfig,
    msg: dict[str, Any],
    api_caller: Callable[..., dict[str, Any]] | None = None,
) -> tuple[list[str], list[str], str | None]:
    regular_files: list[str] = []
    voice_files: list[str] = []

    def check_pre_size(obj: dict[str, Any]) -> None:
        sz = int(obj.get("file_size") or 0)
        if sz > MAX_DOWNLOAD_BYTES:
            raise MediaTooLargeError(f"Attachment size ({sz} bytes) exceeds 20 MiB limit")

    try:
        photos = msg.get("photo")
        if isinstance(photos, list) and photos:
            best = photos[-1]
            if isinstance(best, dict) and best.get("file_id"):
                check_pre_size(best)
                dl = download_telegram_media(cfg, str(best["file_id"]), ".jpg", api_caller=api_caller)
                regular_files.append(str(dl))

        voice = msg.get("voice")
        if isinstance(voice, dict) and voice.get("file_id"):
            check_pre_size(voice)
            dl = download_telegram_media(cfg, str(voice["file_id"]), ".ogg", api_caller=api_caller)
            voice_files.append(str(dl))

        audio = msg.get("audio")
        if isinstance(audio, dict) and audio.get("file_id"):
            check_pre_size(audio)
            dl = download_telegram_media(cfg, str(audio["file_id"]), ".mp3", api_caller=api_caller)
            voice_files.append(str(dl))

        doc = msg.get("document")
        if isinstance(doc, dict) and doc.get("file_id"):
            check_pre_size(doc)
            orig_ext = Path(str(doc.get("file_name") or "")).suffix.lower() or ".bin"
            dl = download_telegram_media(cfg, str(doc["file_id"]), orig_ext, api_caller=api_caller)
            if orig_ext in VOICE_EXTENSIONS:
                voice_files.append(str(dl))
            else:
                regular_files.append(str(dl))
    except MediaTooLargeError:
        warn = (
            "Вложение превышает лимит 20 МБ и не было загружено."
            if cfg.lang == "ru"
            else "Attachment exceeds the 20 MiB limit and was rejected."
        )
        return [], [], warn
    except (RuntimeError, bridge.TelegramHttpError, OSError) as exc:
        safe_detail = bridge.mask_token(str(exc), cfg.bot_token)[:240]
        err_msg = (
            f"Не удалось загрузить вложение из Telegram: {safe_detail}"
            if cfg.lang == "ru"
            else f"Failed to download Telegram attachment: {safe_detail}"
        )
        return [], [], err_msg

    return regular_files, voice_files, None


def _default_dispatch(
    cfg: bridge.BridgeRuntimeConfig,
    msg: dict[str, Any],
    api_caller: Callable[..., dict[str, Any]] | None = None,
) -> str:
    reg_files, voice_files, size_err = _extract_and_download_attachments(cfg, msg, api_caller=api_caller)
    if size_err:
        return size_err

    text = str(msg.get("text") or msg.get("caption") or "").strip()
    tid_val = msg.get("message_thread_id")
    thread_id = str(tid_val) if isinstance(tid_val, int) and tid_val > 0 else ""

    reply_msg = msg.get("reply_to_message")
    reply_text = ""
    if isinstance(reply_msg, dict):
        reply_text = str(reply_msg.get("text") or reply_msg.get("caption") or "")

    return bridge.handle_owner_text(
        cfg=cfg,
        text=text,
        thread_id=thread_id,
        reply_to_text=reply_text,
        attachments=reg_files,
        voice_attachments=voice_files,
    )


def poll_once(
    cfg: bridge.BridgeRuntimeConfig,
    api_caller: Callable[..., dict[str, Any]] | None = None,
    message_dispatcher: Callable[[bridge.BridgeRuntimeConfig, dict[str, Any]], str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    caller = api_caller or bridge.telegram_api_json
    dispatcher = message_dispatcher or (lambda c, m: _default_dispatch(c, m, api_caller=caller))

    with bridge.state_lock(cfg.state_dir):
        state = bridge.load_state_unlocked(cfg)
        last_uid = state.get("last_update_id")

    req_payload: dict[str, Any] = {
        "timeout": cfg.poll_timeout_sec,
        "allowed_updates": ["message"],
    }
    if isinstance(last_uid, int):
        req_payload["offset"] = last_uid + 1

    sock_timeout = compute_poll_socket_timeout(cfg.poll_timeout_sec)
    try:
        resp = caller(cfg, "getUpdates", req_payload, sock_timeout)
    except bridge.TelegramHttpError as exc:
        if exc.status_code == 409:
            print(
                bridge.mask_token(
                    "[telegram-agent-bridge] fatal HTTP 409 Conflict from Telegram getUpdates: "
                    "another bot consumer is polling the same token. Stopping (exit 78).",
                    cfg.bot_token,
                ),
                file=sys.stderr,
                flush=True,
            )
            raise PollerConflictExit(bridge.EX_CONFIG) from None
        if exc.status_code == 429:
            wait_s = exc.retry_after if exc.retry_after > 0 else 5.0
            sleep_fn(wait_s)
            return 0
        print(bridge.mask_token(f"[telegram-agent-bridge] HTTP error: {exc}", cfg.bot_token), file=sys.stderr, flush=True)
        sleep_fn(2.0)
        return 0
    except Exception as exc:
        print(bridge.mask_token(f"[telegram-agent-bridge] poll error: {exc}", cfg.bot_token), file=sys.stderr, flush=True)
        sleep_fn(2.0)
        return 0

    updates = resp.get("result")
    if not isinstance(updates, list):
        return 0

    processed = 0
    for upd in updates:
        if not isinstance(upd, dict):
            continue
        uid = upd.get("update_id")
        if isinstance(uid, int):
            with bridge.state_lock(cfg.state_dir):
                st = bridge.load_state_unlocked(cfg)
                cur_last = st.get("last_update_id")
                if not isinstance(cur_last, int) or uid > cur_last:
                    st["last_update_id"] = uid
                    bridge.save_state_unlocked(cfg, st)

        if "edited_message" in upd and "message" not in upd:
            continue
        msg = upd.get("message")
        if not isinstance(msg, dict):
            continue
        if not is_authorized_owner_message(cfg, msg):
            continue

        reply = dispatcher(cfg, msg)
        processed += 1
        if reply:
            send_payload: dict[str, Any] = {
                "chat_id": cfg.owner_id,
                "text": reply[:4000],
            }
            tid_val = msg.get("message_thread_id")
            if isinstance(tid_val, int) and tid_val > 0:
                send_payload["message_thread_id"] = tid_val
            try:
                caller(cfg, "sendMessage", send_payload, 20.0)
            except Exception as exc:
                print(
                    bridge.mask_token(f"[telegram-agent-bridge] sendMessage ack error: {exc}", cfg.bot_token),
                    file=sys.stderr,
                    flush=True,
                )

    return processed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="telegram-agent-bridge-poller")
    parser.add_argument("--once", action="store_true", help="Perform a single getUpdates cycle and exit")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    try:
        cfg = bridge.load_bridge_config(os.environ, require_bot_token=True)
    except bridge.ConfigError as exc:
        raw_tok = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        print(f"[telegram-agent-bridge] configuration error: {bridge.mask_token(str(exc), raw_tok)}", file=sys.stderr, flush=True)
        return bridge.EX_CONFIG

    lock_fp = acquire_poller_lock(cfg.state_dir)
    if lock_fp is None:
        print(
            f"[telegram-agent-bridge] another standalone poller instance is already running "
            f"(poller.lock is held in {cfg.state_dir}).",
            file=sys.stderr,
            flush=True,
        )
        return 1

    try:
        if args.once:
            try:
                poll_once(cfg)
            except PollerConflictExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else bridge.EX_CONFIG
            return 0

        while True:
            try:
                poll_once(cfg)
            except PollerConflictExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else bridge.EX_CONFIG
            except KeyboardInterrupt:
                return 0
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fp.close()


if __name__ == "__main__":
    raise SystemExit(main())
