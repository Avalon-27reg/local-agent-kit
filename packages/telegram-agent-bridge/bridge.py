"""Core routing, configuration validation, workspace sandboxing, locking, and process control."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EX_CONFIG = 78
OWNER_ID_RE = re.compile(r"^[1-9][0-9]{4,14}$")
BOT_TOKEN_RE = re.compile(r"^([0-9]{4,15}):([A-Za-z0-9_-]{6,})$")
TOKEN_IN_TEXT_RE = re.compile(r"\b([0-9]{4,15}):([A-Za-z0-9_-]{8,})\b")

MAX_SEND_BYTES = 49 * 1024 * 1024
SEND_DOC_THRESHOLD_BYTES = 10 * 1024 * 1024
INBOX_TTL_SEC = 600
INBOX_CLEANUP_DAYS = 7
STARTING_GRACE_SEC = 90.0
GET_FILE_MAX_DEPTH = 5
GET_FILE_MAX_VISITED = 5000

GET_FILE_PRUNED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        "venv",
        ".venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        "dist",
        "build",
        ".next",
        "target",
    }
)

FORBIDDEN_EXACT_SEGMENTS = {
    ".env",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".git",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    ".pgpass",
    "config.sqlite",
    "auth.json",
    ".credentials.json",
}

FORBIDDEN_SUFFIXES = (
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".kdbx",
)

FORBIDDEN_SUBSTRINGS = (
    "secret",
    "token",
    "credential",
)

DEFAULT_MODELS: dict[str, tuple[str, str]] = {
    "neon": ("gemini-4-neon-high", "Gemini Neon (High)"),
    "xhigh": ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
    "orch": ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    "carbon": ("gemini-4-carbon-high", "Gemini Carbon (High)"),
    "fast": ("gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
    "opus": ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    "sonnet": ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
}

REPLY_JOB_RE = re.compile(r"(?:Job|Agent|Antigravity|Task|задач[аеиу]|ветк[аеиу])\s*#(\d+)", re.IGNORECASE)
TRAILING_BRANCH_RE = re.compile(
    r"(?:\s*\|\s*(?:branch|job|ветк[аеиу])\s*#?(\d+)\s*$|\s*\(?\b(?:branch|job|ветк[аеиу])\s*#(\d+)\)?\s*$)",
    re.IGNORECASE,
)
LEADING_HASH_RE = re.compile(r"^#(\d+)\s+(.+)$", re.DOTALL)
LEADING_NEW_PREFIX_RE = re.compile(
    r"^(?:новая(?:\s+тема|\s+ветка|\s+задача)?|заново|new)\s*:\s*(.+)$",
    re.IGNORECASE | re.DOTALL,
)


class ConfigError(ValueError):
    """Fatal configuration error (maps to exit code 78)."""


class TelegramHttpError(RuntimeError):
    def __init__(self, status_code: int, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after


def mask_token(text: str, token: str = "") -> str:
    masked = text
    if token:
        m = BOT_TOKEN_RE.match(token.strip())
        if m:
            bot_id, secret = m.group(1), m.group(2)
            masked = masked.replace(token.strip(), f"{bot_id}:[REDACTED]")
            if len(secret) >= 6:
                masked = masked.replace(secret, "[REDACTED]")
        else:
            masked = masked.replace(token, "[REDACTED]")
    return TOKEN_IN_TEXT_RE.sub(r"\1:[REDACTED]", masked)


@dataclass
class BridgeRuntimeConfig:
    owner_id: int
    owner_id_str: str
    bot_token: str
    api_base: str
    state_dir: Path
    workspaces: dict[str, Path]
    default_workspace: str
    lang: str
    default_mode: str
    allow_write: bool
    backend: str
    agy_bin: str
    runner_bin: str
    openai_base_url: str
    openai_model: str
    openai_api_key: str
    custom_plan_argv: list[str]
    custom_work_argv: list[str]
    poll_timeout_sec: int
    job_timeout_sec: int
    max_concurrent: int
    auto_continue_hours: float
    stop_grace_sec: float
    send_cmd: str


def _has_forbidden_secret_segment(parts: tuple[str, ...]) -> bool:
    lowered = [p.lower() for p in parts if p and p != os.sep]
    for idx, seg in enumerate(lowered):
        if seg in FORBIDDEN_EXACT_SEGMENTS:
            return True
        if seg.startswith(".env"):
            return True
        if seg.endswith(FORBIDDEN_SUFFIXES):
            return True
        if any(sub in seg for sub in FORBIDDEN_SUBSTRINGS):
            return True
        if seg == ".config" and idx + 1 < len(lowered) and lowered[idx + 1] == "gh":
            return True
    return False


def _forbidden_workspace_roots(env: Mapping[str, str]) -> set[Path]:
    roots: set[Path] = set()
    candidates = [
        "/",
        "/tmp",
        "/var/tmp",
        "/private/tmp",
        "/etc",
        "/root",
        "/var",
        "/usr",
        "/proc",
        "/sys",
        "/dev",
    ]
    env_home = env.get("HOME", "").strip()
    if env_home:
        candidates.append(env_home)
    try:
        candidates.append(str(Path.home()))
    except RuntimeError:
        pass
    try:
        candidates.append(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        pass

    for raw in candidates:
        p = Path(raw)
        roots.add(p)
        try:
            roots.add(p.resolve())
        except OSError:
            continue
    return roots


def _parse_workspaces(env: Mapping[str, str]) -> tuple[dict[str, Path], str]:
    workspaces: dict[str, Path] = {}
    default_alias = ""

    ws_file = env.get("WORKSPACES_FILE", "").strip()
    raw_ws = env.get("ALLOWED_WORKSPACES", "").strip()

    raw_entries: list[tuple[str, str]] = []
    if ws_file:
        wf_path = Path(ws_file).expanduser()
        if not wf_path.is_file():
            raise ConfigError(f"WORKSPACES_FILE does not exist: {wf_path}")
        try:
            wf_data = json.loads(wf_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ConfigError(f"WORKSPACES_FILE contains invalid JSON: {exc}") from exc
        if not isinstance(wf_data, dict) or not isinstance(wf_data.get("workspaces"), dict):
            raise ConfigError("WORKSPACES_FILE must contain a 'workspaces' object")
        default_alias = str(wf_data.get("default") or "").strip().lower()
        for k, v in wf_data["workspaces"].items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise ConfigError("Workspace entries in WORKSPACES_FILE must map string aliases to string paths")
            raw_entries.append((k.strip().lower(), v.strip()))

    if raw_ws:
        if raw_ws.startswith("{"):
            try:
                ws_obj = json.loads(raw_ws)
            except ValueError as exc:
                raise ConfigError(f"ALLOWED_WORKSPACES JSON parse error: {exc}") from exc
            if not isinstance(ws_obj, dict):
                raise ConfigError("ALLOWED_WORKSPACES JSON must be an object")
            for k, v in ws_obj.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    raise ConfigError("ALLOWED_WORKSPACES JSON entries must be strings")
                raw_entries.append((k.strip().lower(), v.strip()))
        else:
            for item in re.split(r"[:;,]+", raw_ws):
                piece = item.strip()
                if not piece:
                    continue
                if "=" in piece:
                    alias, p_str = piece.split("=", 1)
                    raw_entries.append((alias.strip().lower(), p_str.strip()))
                else:
                    inferred = Path(piece).name.strip().lower() or "workspace"
                    raw_entries.append((inferred, piece))

    if not raw_entries:
        raise ConfigError(
            "ALLOWED_WORKSPACES (or WORKSPACES_FILE) is required and cannot be empty. "
            "Configure explicit project directories."
        )

    forbidden_roots = _forbidden_workspace_roots(env)
    for alias, path_str in raw_entries:
        if not alias or not re.fullmatch(r"[a-z0-9._-]+", alias):
            raise ConfigError(f"Invalid workspace alias {alias!r}; use lowercase letters, digits, '.', '_', or '-'")
        if not path_str:
            raise ConfigError(f"Empty path for workspace {alias!r}")
        raw_path = Path(path_str).expanduser()
        if not raw_path.exists() or not raw_path.is_dir():
            raise ConfigError(f"Workspace directory for {alias!r} does not exist: {raw_path}")
        resolved = raw_path.resolve(strict=True)
        if raw_path in forbidden_roots or resolved in forbidden_roots:
            raise ConfigError(
                f"Refusing dangerous broad root directory {str(resolved)!r} in ALLOWED_WORKSPACES; "
                "specify concrete nested project subdirectories instead."
            )
        if _has_forbidden_secret_segment(raw_path.parts) or _has_forbidden_secret_segment(resolved.parts):
            raise ConfigError(f"Workspace directory {str(resolved)!r} contains a forbidden secret path segment")
        workspaces[alias] = resolved

    if not default_alias or default_alias not in workspaces:
        default_alias = next(iter(workspaces.keys()))
    return workspaces, default_alias


def _parse_argv_json(raw: str, var_name: str) -> list[str]:
    cleaned = raw.strip()
    if not cleaned:
        return []
    try:
        parsed = json.loads(cleaned)
    except ValueError as exc:
        raise ConfigError(f"{var_name} must be a valid JSON array of strings: {exc}") from exc
    if not isinstance(parsed, list) or not parsed or not all(isinstance(x, str) and x for x in parsed):
        raise ConfigError(f"{var_name} must be a non-empty JSON array of non-empty strings")
    return list(parsed)


def load_bridge_config(
    env: Mapping[str, str] | None = None,
    require_bot_token: bool = False,
) -> BridgeRuntimeConfig:
    source = os.environ if env is None else env
    raw_token = source.get("TELEGRAM_BOT_TOKEN", "").strip()

    owner_raw = source.get("OWNER_TELEGRAM_ID", "").strip()
    if not OWNER_ID_RE.fullmatch(owner_raw):
        raise ConfigError(
            "OWNER_TELEGRAM_ID is required and must match ^[1-9][0-9]{4,14}$ (fail-closed owner-only guard)."
        )
    owner_id = int(owner_raw, 10)

    if require_bot_token:
        if not raw_token or not BOT_TOKEN_RE.fullmatch(raw_token):
            raise ConfigError(
                mask_token(
                    "TELEGRAM_BOT_TOKEN is missing or malformed for standalone Telegram transport.",
                    raw_token,
                )
            )

    workspaces, default_ws = _parse_workspaces(source)

    lang = (source.get("BOT_LANG", "en").strip() or "en").lower()
    if lang not in {"en", "ru"}:
        raise ConfigError(f"BOT_LANG must be 'en' or 'ru', got {lang!r}")

    allow_write = source.get("AGENT_ALLOW_WRITE", "0").strip() == "1"
    default_mode = (source.get("AGENT_DEFAULT_MODE", "plan").strip() or "plan").lower()
    if default_mode not in {"plan", "work"}:
        raise ConfigError(f"AGENT_DEFAULT_MODE must be 'plan' or 'work', got {default_mode!r}")
    if default_mode == "work" and not allow_write:
        raise ConfigError("AGENT_DEFAULT_MODE=work requires explicit AGENT_ALLOW_WRITE=1")

    backend = (source.get("AGENT_BACKEND", "agy").strip() or "agy").lower()
    if backend not in {"agy", "openai_local", "custom_argv"}:
        raise ConfigError(f"AGENT_BACKEND must be 'agy', 'openai_local', or 'custom_argv', got {backend!r}")

    custom_plan_argv = _parse_argv_json(source.get("AGENT_CUSTOM_PLAN_ARGV_JSON", ""), "AGENT_CUSTOM_PLAN_ARGV_JSON")
    custom_work_argv = _parse_argv_json(source.get("AGENT_CUSTOM_WORK_ARGV_JSON", ""), "AGENT_CUSTOM_WORK_ARGV_JSON")
    if backend == "custom_argv" and not custom_plan_argv:
        raise ConfigError("AGENT_BACKEND=custom_argv requires AGENT_CUSTOM_PLAN_ARGV_JSON")

    xdg_state = source.get("XDG_STATE_HOME", "").strip()
    if not xdg_state:
        home_base = source.get("HOME", "").strip() or str(Path.home())
        xdg_state = str(Path(home_base) / ".local" / "state")
    state_dir_raw = source.get("TELEGRAM_BRIDGE_STATE_DIR", "").strip()
    state_dir = Path(state_dir_raw).expanduser() if state_dir_raw else (Path(xdg_state) / "local-agent-kit" / "telegram-bridge")
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        state_dir.chmod(0o700)
    except OSError:
        pass

    self_dir = Path(__file__).resolve().parent
    runner_bin = source.get("TELEGRAM_BRIDGE_RUNNER_BIN", "").strip() or str(self_dir / "runner.py")
    agy_bin = source.get("AGY_BIN", "").strip() or "agy"
    api_base = (source.get("TELEGRAM_API_BASE", "https://api.telegram.org").strip() or "https://api.telegram.org").rstrip("/")

    try:
        poll_timeout = max(1, int(source.get("TELEGRAM_POLL_TIMEOUT_SEC", "25").strip() or "25", 10))
        job_timeout = max(5, int(source.get("TELEGRAM_JOB_TIMEOUT_SEC", "1800").strip() or "1800", 10))
        max_concurrent = max(1, int(source.get("TELEGRAM_MAX_CONCURRENT", "2").strip() or "2", 10))
        auto_continue_hours = float(source.get("TELEGRAM_AUTO_CONTINUE_HOURS", "4.0").strip() or "4.0")
        stop_grace_sec = max(0.05, float(source.get("TELEGRAM_BRIDGE_STOP_GRACE_SEC", "10.0").strip() or "10.0"))
    except ValueError as exc:
        raise ConfigError(f"Numeric configuration parse error: {exc}") from exc

    return BridgeRuntimeConfig(
        owner_id=owner_id,
        owner_id_str=owner_raw,
        bot_token=raw_token,
        api_base=api_base,
        state_dir=state_dir,
        workspaces=workspaces,
        default_workspace=default_ws,
        lang=lang,
        default_mode=default_mode,
        allow_write=allow_write,
        backend=backend,
        agy_bin=agy_bin,
        runner_bin=runner_bin,
        openai_base_url=(source.get("OPENAI_LOCAL_BASE_URL", "http://127.0.0.1:8096/v1").strip() or "http://127.0.0.1:8096/v1").rstrip("/"),
        openai_model=source.get("OPENAI_LOCAL_MODEL", "qwen3-coder").strip() or "qwen3-coder",
        openai_api_key=source.get("OPENAI_LOCAL_API_KEY", "local-empty").strip() or "local-empty",
        custom_plan_argv=custom_plan_argv,
        custom_work_argv=custom_work_argv,
        poll_timeout_sec=poll_timeout,
        job_timeout_sec=job_timeout,
        max_concurrent=max_concurrent,
        auto_continue_hours=auto_continue_hours,
        stop_grace_sec=stop_grace_sec,
        send_cmd=source.get("TELEGRAM_SEND_CMD", "").strip(),
    )


def utc_now_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


@contextlib.contextmanager
def state_lock(state_dir: Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_file = state_dir / "state.lock"
    with open(lock_file, "a+", encoding="utf-8") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def job_meta_lock(job_dir: Path) -> Iterator[None]:
    """Serializes reads and writes of `job.json` via `job_meta.lock` (never touching runner's `job.lock`)."""
    job_dir.mkdir(parents=True, exist_ok=True)
    lock_file = job_dir / "job_meta.lock"
    with open(lock_file, "a+", encoding="utf-8") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)


def save_job_json(job_dir: Path, data: Mapping[str, Any]) -> dict[str, Any]:
    snapshot = dict(data)
    with job_meta_lock(job_dir):
        atomic_write_json(job_dir / "job.json", snapshot)
    return snapshot


def update_job_json(
    job_dir: Path,
    mutator_fn: Callable[[dict[str, Any]], Any],
) -> dict[str, Any] | None:
    jf = job_dir / "job.json"
    if not jf.is_file():
        return None
    with job_meta_lock(job_dir):
        if not jf.is_file():
            return None
        try:
            current = json.loads(jf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(current, dict):
            return None
        before_serialized = json.dumps(current, ensure_ascii=False, sort_keys=True)
        mutator_fn(current)
        after_serialized = json.dumps(current, ensure_ascii=False, sort_keys=True)
        if after_serialized != before_serialized:
            atomic_write_json(jf, current)
        return current


def _attach_spawned_runner_pid(job_dir: Path, proc_pid: int) -> dict[str, Any] | None:
    def _mutate(cur: dict[str, Any]) -> None:
        if cur.get("status") == "starting":
            cur["pid"] = proc_pid
            cur["pgid"] = proc_pid

    return update_job_json(job_dir, _mutate)


def _default_state_dict(cfg: BridgeRuntimeConfig) -> dict[str, Any]:
    return {
        "default_workspace": cfg.default_workspace,
        "default_model": "neon",
        "default_target": "agent",
        "auto_continue_hours": cfg.auto_continue_hours,
        "next_id": 1,
        "last_job_id": "",
        "last_update_id": None,
        "scopes": {},
    }


def load_state_unlocked(cfg: BridgeRuntimeConfig) -> dict[str, Any]:
    sf = cfg.state_dir / "state.json"
    base = _default_state_dict(cfg)
    if sf.is_file():
        try:
            loaded = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                base.update(loaded)
        except (OSError, ValueError):
            pass
    if not isinstance(base.get("scopes"), dict):
        base["scopes"] = {}
    if base.get("default_workspace") not in cfg.workspaces:
        base["default_workspace"] = cfg.default_workspace
    return base


def save_state_unlocked(cfg: BridgeRuntimeConfig, state: dict[str, Any]) -> None:
    atomic_write_json(cfg.state_dir / "state.json", state)


def allocate_job_slot(cfg: BridgeRuntimeConfig) -> str:
    jobs_root = cfg.state_dir / "jobs"
    with state_lock(cfg.state_dir):
        jobs_root.mkdir(parents=True, exist_ok=True)
        state = load_state_unlocked(cfg)
        candidate = max(1, int(state.get("next_id", 1)))
        while True:
            job_id = str(candidate)
            job_dir = jobs_root / job_id
            try:
                job_dir.mkdir(parents=False, exist_ok=False)
                (job_dir / "out").mkdir(exist_ok=True)
                state["next_id"] = candidate + 1
                save_state_unlocked(cfg, state)
                return job_id
            except FileExistsError:
                candidate += 1


def is_safe_send_path(
    path: Path,
    workspaces: Mapping[str, Path],
    extra_out_dir: Path | None = None,
) -> bool:
    raw_expanded = Path(str(path)).expanduser()
    if _has_forbidden_secret_segment(raw_expanded.parts):
        return False
    try:
        resolved = raw_expanded.resolve(strict=True)
    except OSError:
        return False
    if not resolved.is_file():
        return False
    if _has_forbidden_secret_segment(resolved.parts):
        return False

    allowed_roots = [ws.resolve() for ws in workspaces.values()]
    if extra_out_dir is not None:
        try:
            allowed_roots.append(extra_out_dir.resolve())
        except OSError:
            pass

    inside_allowed = False
    for root in allowed_roots:
        if resolved != root and resolved.is_relative_to(root):
            inside_allowed = True
            break
    if not inside_allowed:
        return False

    try:
        size = resolved.stat().st_size
    except OSError:
        return False
    return 0 <= size <= MAX_SEND_BYTES


def telegram_api_json(
    cfg: BridgeRuntimeConfig,
    method: str,
    payload: Mapping[str, Any],
    timeout: float = 30.0,
) -> dict[str, Any]:
    url = f"{cfg.api_base}/bot{cfg.bot_token}/{method}"
    raw_body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
            if not isinstance(data, dict) or not data.get("ok", False):
                raise TelegramHttpError(resp.status, mask_token(f"Telegram API {method} returned non-ok response", cfg.bot_token))
            return data
    except urllib.error.HTTPError as exc:
        err_bytes = b""
        try:
            err_bytes = exc.read(16384)
        except OSError:
            err_bytes = b""
        retry_after = 0.0
        hdr_ra = exc.headers.get("Retry-After") if exc.headers else None
        if hdr_ra and hdr_ra.strip().isdigit():
            retry_after = float(hdr_ra.strip())
        if err_bytes:
            try:
                parsed_err = json.loads(err_bytes.decode("utf-8", "replace"))
                if isinstance(parsed_err, dict):
                    ra_param = (parsed_err.get("parameters") or {}).get("retry_after")
                    if isinstance(ra_param, (int, float)) and ra_param > 0:
                        retry_after = float(ra_param)
            except ValueError:
                pass
        safe_msg = mask_token(f"Telegram HTTP {exc.code} on {method}", cfg.bot_token)
        raise TelegramHttpError(exc.code, safe_msg, retry_after=retry_after) from None
    except Exception as exc:
        raise RuntimeError(mask_token(f"Telegram network error on {method}: {exc}", cfg.bot_token)) from None


def telegram_api_multipart_file(
    cfg: BridgeRuntimeConfig,
    method: str,
    field_name: str,
    file_path: Path,
    thread_id: str = "",
    caption: str = "",
    timeout: float = 90.0,
) -> dict[str, Any]:
    boundary = f"----LocalAgentKitBoundary{uuid.uuid4().hex}"
    body = bytearray()

    def add_field(name: str, val: str) -> None:
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        body.extend(val.encode("utf-8") + b"\r\n")

    add_field("chat_id", cfg.owner_id_str)
    tid = thread_id.strip()
    if tid and tid.isdigit():
        add_field("message_thread_id", tid)
    if caption:
        add_field("caption", caption[:1000])

    file_bytes = file_path.read_bytes()
    safe_filename = file_path.name.replace('"', "_")
    body.extend(f"--{boundary}\r\n".encode("ascii"))
    body.extend(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_filename}"\r\n'.encode("utf-8")
    )
    body.extend(b"Content-Type: application/octet-stream\r\n\r\n")
    body.extend(file_bytes + b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))

    url = f"{cfg.api_base}/bot{cfg.bot_token}/{method}"
    req = urllib.request.Request(
        url,
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise TelegramHttpError(exc.code, mask_token(f"Telegram HTTP {exc.code} on {method}", cfg.bot_token)) from None
    except Exception as exc:
        raise RuntimeError(mask_token(f"Telegram upload error on {method}: {exc}", cfg.bot_token)) from None


def pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def pgid_is_alive(pgid: int | None) -> bool:
    if not pgid or pgid <= 0:
        return False
    try:
        os.killpg(int(pgid), 0)
        return True
    except OSError:
        return False


def terminate_process_group(pgid: int | None, grace_sec: float = 10.0) -> None:
    if not pgid or pgid <= 0:
        return
    target_pgid = int(pgid)
    if target_pgid == os.getpgrp():
        return
    if not pgid_is_alive(target_pgid):
        return
    try:
        os.killpg(target_pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + max(0.05, grace_sec)
    while time.monotonic() < deadline:
        if not pgid_is_alive(target_pgid):
            return
        time.sleep(0.04)
    try:
        os.killpg(target_pgid, signal.SIGKILL)
    except OSError:
        return


def _job_is_busy(job: Mapping[str, Any]) -> bool:
    st = job.get("status")
    if st == "running":
        return pid_is_alive(job.get("pid")) or pgid_is_alive(job.get("child_pgid"))
    if st == "starting":
        if pid_is_alive(job.get("pid")):
            return True
        created_ts = float(job.get("created_ts") or 0)
        return (time.time() - created_ts) <= STARTING_GRACE_SEC
    return False


def load_job(cfg: BridgeRuntimeConfig, job_id: str) -> dict[str, Any] | None:
    job_dir = cfg.state_dir / "jobs" / str(job_id)
    jf = job_dir / "job.json"
    if not jf.is_file():
        return None

    def _refresh_stale(job: dict[str, Any]) -> None:
        if job.get("status") == "running" and not _job_is_busy(job):
            job["status"] = "interrupted"
        elif job.get("status") == "starting":
            created_ts = float(job.get("created_ts") or 0)
            if not pid_is_alive(job.get("pid")) and created_ts and (time.time() - created_ts) > STARTING_GRACE_SEC:
                job["status"] = "interrupted"

    return update_job_json(job_dir, _refresh_stale)


def list_all_jobs(cfg: BridgeRuntimeConfig) -> list[dict[str, Any]]:
    jobs_dir = cfg.state_dir / "jobs"
    if not jobs_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for entry in jobs_dir.iterdir():
        if entry.is_dir() and entry.name.isdigit():
            loaded = load_job(cfg, entry.name)
            if loaded:
                items.append(loaded)
    items.sort(key=lambda j: int(j.get("id", 0)), reverse=True)
    return items


def _scope_key(thread_id: str) -> str:
    tid = thread_id.strip()
    return f"topic:{tid}" if (tid and tid.isdigit()) else "main"


def _ensure_scope_unlocked(
    cfg: BridgeRuntimeConfig,
    state: dict[str, Any],
    scope_key: str,
    topic_name: str = "",
) -> dict[str, Any]:
    scopes = state.setdefault("scopes", {})
    if scope_key not in scopes or not isinstance(scopes.get(scope_key), dict):
        ws = str(state.get("default_workspace") or cfg.default_workspace)
        if ws not in cfg.workspaces:
            ws = cfg.default_workspace
        target = str(state.get("default_target") or "agent")
        cleaned_topic = topic_name.strip().lower()
        if cleaned_topic:
            if "qwen" in cleaned_topic:
                target = "qwen"
            else:
                for token in re.split(r"[\s/|,.:;()_-]+", cleaned_topic):
                    if token in cfg.workspaces:
                        ws = token
                        break
        scopes[scope_key] = {
            "target": target,
            "mode": cfg.default_mode,
            "workspace": ws,
            "model": str(state.get("default_model") or "neon"),
            "active_job_id": "" if scope_key.startswith("topic:") else str(state.get("last_job_id") or ""),
            "active_updated_ts": 0.0,
            "force_new": False,
            "topic_name": topic_name.strip(),
        }
    scope = scopes[scope_key]
    if scope.get("workspace") not in cfg.workspaces:
        scope["workspace"] = cfg.default_workspace
    if not cfg.allow_write:
        scope["mode"] = "plan"
    if topic_name.strip() and not scope.get("topic_name"):
        scope["topic_name"] = topic_name.strip()
    return scope


def stage_inbound_files(
    cfg: BridgeRuntimeConfig,
    regular_paths: list[str],
    voice_paths: list[str],
    direct: bool,
) -> None:
    if not regular_paths and not voice_paths:
        return
    inbox_dir = cfg.state_dir / "inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - INBOX_CLEANUP_DAYS * 86400
    for old_f in inbox_dir.iterdir():
        try:
            if old_f.is_file() and old_f.stat().st_mtime < cutoff:
                old_f.unlink(missing_ok=True)
        except OSError:
            continue

    now_ts = time.time()
    saved_reg: list[str] = []
    saved_voice: list[str] = []

    for idx, src_str in enumerate(regular_paths):
        src = Path(src_str)
        if not src.is_file():
            continue
        if src.resolve().parent == inbox_dir.resolve():
            saved_reg.append(str(src.resolve()))
            continue
        ext = src.suffix if (src.suffix and len(src.suffix) <= 10) else ".bin"
        dst = inbox_dir / f"{int(now_ts * 1000)}_{idx}_reg{ext}"
        shutil.copy2(src, dst)
        saved_reg.append(str(dst))

    for idx, src_str in enumerate(voice_paths):
        src = Path(src_str)
        if not src.is_file():
            continue
        if src.resolve().parent == inbox_dir.resolve():
            saved_voice.append(str(src.resolve()))
            continue
        ext = src.suffix if (src.suffix and len(src.suffix) <= 10) else ".ogg"
        dst = inbox_dir / f"{int(now_ts * 1000)}_{idx}_voice{ext}"
        shutil.copy2(src, dst)
        saved_voice.append(str(dst))

    ib_file = cfg.state_dir / "inbox_recent.json"
    with state_lock(cfg.state_dir):
        items: list[dict[str, Any]] = []
        if ib_file.is_file():
            try:
                loaded = json.loads(ib_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    items = loaded
            except (OSError, ValueError):
                items = []
        items = [it for it in items if now_ts - float(it.get("ts", 0)) <= INBOX_TTL_SEC]
        for p in saved_reg:
            items.append({"path": p, "ts": now_ts, "direct": direct, "is_voice": False, "used": False})
        for p in saved_voice:
            items.append({"path": p, "ts": now_ts, "direct": True, "is_voice": True, "used": False})
        atomic_write_json(ib_file, items[-30:])


def consume_staged_files(cfg: BridgeRuntimeConfig, include_voice: bool = True) -> tuple[list[str], list[str]]:
    ib_file = cfg.state_dir / "inbox_recent.json"
    with state_lock(cfg.state_dir):
        if not ib_file.is_file():
            return [], []
        try:
            items = json.loads(ib_file.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return [], []
        except (OSError, ValueError):
            return [], []

        now_ts = time.time()
        fresh = [
            it
            for it in items
            if now_ts - float(it.get("ts", 0)) <= INBOX_TTL_SEC and Path(str(it.get("path", ""))).is_file()
        ]
        reg_unused = [it for it in fresh if not it.get("used") and not it.get("is_voice")]
        direct_reg = [it for it in reg_unused if it.get("direct") and (now_ts - float(it.get("ts", 0))) <= 15]
        chosen_reg = direct_reg if direct_reg else reg_unused
        chosen_voice = (
            [it for it in fresh if not it.get("used") and it.get("is_voice") and (now_ts - float(it.get("ts", 0))) <= 30]
            if include_voice
            else []
        )

        reg_out: list[str] = []
        voice_out: list[str] = []
        chosen_paths = {it["path"] for it in (*chosen_reg, *chosen_voice)}
        for it in fresh:
            if it["path"] in chosen_paths:
                it["used"] = True
                if it.get("is_voice"):
                    if it["path"] not in voice_out:
                        voice_out.append(it["path"])
                else:
                    if it["path"] not in reg_out:
                        reg_out.append(it["path"])
        atomic_write_json(ib_file, fresh[-30:])
        return reg_out, voice_out


def _msg(cfg: BridgeRuntimeConfig, en: str, ru: str) -> str:
    return ru if cfg.lang == "ru" else en


def _format_help(cfg: BridgeRuntimeConfig, scope: Mapping[str, Any], scope_key: str) -> str:
    ws = scope.get("workspace", cfg.default_workspace)
    mkey = scope.get("model", "neon")
    mlabel = DEFAULT_MODELS.get(mkey, DEFAULT_MODELS["neon"])[1]
    mode = scope.get("mode", cfg.default_mode)
    target = scope.get("target", "agent")
    active_id = scope.get("active_job_id") or "-"
    ws_list = ", ".join(sorted(cfg.workspaces.keys()))

    if cfg.lang == "ru":
        ro_note = "разрешена запись (work)" if cfg.allow_write else "строгий read-only (plan; запись требует AGENT_ALLOW_WRITE=1)"
        return (
            f"Telegram Agent Bridge ({scope_key})\n"
            f"Воркспейс: `{ws}` (доступно: {ws_list})\n"
            f"Модель: `{mkey}` ({mlabel}) · Режим: `{mode}` ({ro_note}) · Цель: `{target}` · Активная ветка: #{active_id}\n\n"
            "Команды:\n"
            "• Обычный текст, фото, файл или голосовое - запуск/продолжение текущей ветки\n"
            "• Свайп «Ответить» (Reply) на сообщение `#ID` или `/r <ID> <текст>` - продолжить ветку\n"
            "• `/new [задача]` - начать новую чистую ветку\n"
            "• `/plan <задача>` - задача только на чтение\n"
            "• `/q <вопрос>` - асинхронный запрос к локальной модели (`openai_local`)\n"
            "• `/mode [plan|work|agy|qwen]` - переключение режима\n"
            "• `/cd <воркспейс>` · `/m <модель>`\n"
            "• `/get <имя файла>` - отправить файл из разрешённого воркспейса\n"
            "• `/jobs` - список задач · `/show [ID]` - ответ · `/stop [ID|all]` - остановка"
        )
    ro_en = "write enabled (work)" if cfg.allow_write else "strict read-only (plan; write requires AGENT_ALLOW_WRITE=1)"
    return (
        f"Telegram Agent Bridge ({scope_key})\n"
        f"Workspace: `{ws}` (available: {ws_list})\n"
        f"Model: `{mkey}` ({mlabel}) · Mode: `{mode}` ({ro_en}) · Target: `{target}` · Active job: #{active_id}\n\n"
        "Commands:\n"
        "• Send plain text, photo, document, or voice note to start or continue the active branch\n"
        "• Swipe Reply on any `#ID` message or `/r <ID> <prompt>` to resume that branch\n"
        "• `/new [prompt]` - start a fresh conversation branch\n"
        "• `/plan <prompt>` - run in read-only plan mode\n"
        "• `/q <question>` - run an async query against local `openai_local` model\n"
        "• `/mode [plan|work|agy|qwen]` - inspect or switch mode\n"
        "• `/cd <workspace>` · `/m <model>`\n"
        "• `/get <filename>` - fetch a safe file from ALLOWED_WORKSPACES\n"
        "• `/jobs` - list jobs · `/show [ID]` - view output · `/stop [ID|all]` - stop running job"
    )


def _write_blocked_message(cfg: BridgeRuntimeConfig) -> str:
    return _msg(
        cfg,
        "Write mode ('work') is disabled by default. Set AGENT_ALLOW_WRITE=1 in your service environment to enable write operations.",
        "Режим записи ('work') отключён по умолчанию. Задайте AGENT_ALLOW_WRITE=1 в конфигурации сервиса, чтобы разрешить запись.",
    )


def _handle_get_file(cfg: BridgeRuntimeConfig, query: str, thread_id: str) -> str:
    q = query.strip().strip("\"'`")
    if not q:
        return _msg(cfg, "Usage: `/get <relative-path-or-filename>`", "Формат: `/get <путь-или-имя-файла>`")

    candidates: list[Path] = []
    direct = Path(q).expanduser()
    if direct.is_absolute():
        if is_safe_send_path(direct, cfg.workspaces):
            candidates.append(direct.resolve())
    else:
        for ws_root in cfg.workspaces.values():
            cand = ws_root / q
            if cand.exists() and is_safe_send_path(cand, cfg.workspaces):
                candidates.append(cand.resolve())

        if not candidates:
            ql = q.lower()
            for ws_root in cfg.workspaces.values():
                visited_files = 0
                budget_exhausted = False
                for root_str, dirs, files in os.walk(ws_root, topdown=True, followlinks=False):
                    root_path = Path(root_str)
                    try:
                        rel_dir = root_path.relative_to(ws_root)
                    except ValueError:
                        dirs[:] = []
                        continue
                    if len(rel_dir.parts) >= GET_FILE_MAX_DEPTH - 1:
                        dirs[:] = []
                    else:
                        dirs[:] = sorted(
                            d
                            for d in dirs
                            if d.lower() not in GET_FILE_PRUNED_DIRS
                            and d.lower() not in FORBIDDEN_EXACT_SEGMENTS
                            and not d.lower().startswith(".env")
                        )
                    for fname in sorted(files):
                        visited_files += 1
                        if visited_files > GET_FILE_MAX_VISITED:
                            budget_exhausted = True
                            break
                        if ql not in fname.lower():
                            continue
                        cand_path = root_path / fname
                        if is_safe_send_path(cand_path, cfg.workspaces):
                            rp = cand_path.resolve()
                            if rp not in candidates:
                                candidates.append(rp)
                            if len(candidates) >= 8:
                                break
                    if budget_exhausted or len(candidates) >= 8:
                        dirs[:] = []
                        break
                if len(candidates) >= 8:
                    break

    if not candidates:
        return _msg(
            cfg,
            f"File `{q}` not found (or blocked by workspace security policy).",
            f"Файл `{q}` не найден (или заблокирован политикой безопасности воркспейса).",
        )
    if len(candidates) > 1 and not direct.is_absolute():
        listing = "\n".join(f"• `{c.name}` ({c})" for c in candidates[:8])
        return _msg(
            cfg,
            f"Multiple matching files found, please be more specific:\n{listing}",
            f"Найдено несколько файлов, уточните путь:\n{listing}",
        )

    target = candidates[0]
    if cfg.send_cmd:
        cmd = shlex.split(cfg.send_cmd)
        res = subprocess.run(cmd, input=f"MEDIA:{target}\n", text=True, capture_output=True, timeout=60, check=False)
        if res.returncode != 0:
            return _msg(cfg, f"Failed to send `{target.name}`.", f"Не удалось отправить `{target.name}`.")
    elif cfg.bot_token:
        try:
            telegram_api_multipart_file(cfg, "sendDocument", "document", target, thread_id=thread_id)
        except Exception as exc:
            safe_err = mask_token(str(exc), cfg.bot_token)
            return _msg(cfg, f"Failed to send `{target.name}`: {safe_err}", f"Не удалось отправить `{target.name}`: {safe_err}")

    return _msg(cfg, f"Sent file: `{target.name}`", f"Файл отправлен: `{target.name}`")


def stop_single_job(cfg: BridgeRuntimeConfig, job_id: str) -> tuple[bool, str]:
    job_dir = cfg.state_dir / "jobs" / str(job_id)
    jf = job_dir / "job.json"
    if not jf.is_file():
        return False, _msg(cfg, f"Job #{job_id} not found.", f"Задача #{job_id} не найдена.")

    cancel_flag = job_dir / "cancel.flag"
    cancel_flag.write_text(str(time.time()), encoding="utf-8")

    job = load_job(cfg, job_id)
    if not job:
        return False, _msg(cfg, f"Job #{job_id} not found.", f"Задача #{job_id} не найдена.")

    runner_pid = job.get("pid")
    runner_pgid = job.get("pgid")
    child_pgid = job.get("child_pgid")

    was_active = _job_is_busy(job)
    if child_pgid and pgid_is_alive(child_pgid):
        try:
            if int(child_pgid) != os.getpgrp():
                os.killpg(int(child_pgid), signal.SIGTERM)
        except OSError:
            pass

    if runner_pgid and int(runner_pgid) != os.getpgrp() and pgid_is_alive(runner_pgid):
        try:
            os.killpg(int(runner_pgid), signal.SIGTERM)
        except OSError:
            pass
    elif runner_pid and pid_is_alive(runner_pid):
        try:
            os.kill(int(runner_pid), signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + max(0.05, cfg.stop_grace_sec)
    while time.monotonic() < deadline:
        refreshed = load_job(cfg, job_id) or job
        c_pgid = refreshed.get("child_pgid") or child_pgid
        r_pid = refreshed.get("pid") or runner_pid
        if not pid_is_alive(r_pid) and not pgid_is_alive(c_pgid):
            break
        time.sleep(0.04)

    refreshed = load_job(cfg, job_id) or job
    c_pgid = refreshed.get("child_pgid") or child_pgid
    r_pgid = refreshed.get("pgid") or runner_pgid
    if c_pgid and int(c_pgid) != os.getpgrp() and pgid_is_alive(c_pgid):
        try:
            os.killpg(int(c_pgid), signal.SIGKILL)
        except OSError:
            pass
    if r_pgid and int(r_pgid) != os.getpgrp() and pgid_is_alive(r_pgid):
        try:
            os.killpg(int(r_pgid), signal.SIGKILL)
        except OSError:
            pass

    def _mark_stopped(cur: dict[str, Any]) -> None:
        if cur.get("status") in {"starting", "running", "interrupted"}:
            cur["status"] = "stopped"
            cur["finished_ts"] = time.time()
            cur["pid"] = None
            cur["child_pgid"] = None

    latest = update_job_json(job_dir, _mark_stopped) or job

    if not was_active and latest.get("status") not in {"stopped"}:
        return False, _msg(
            cfg,
            f"Job #{job_id} is already finished (status: {latest.get('status')}).",
            f"Задача #{job_id} уже завершена (статус: {latest.get('status')}).",
        )
    return True, _msg(cfg, f"Stopped job #{job_id}.", f"Остановлена задача #{job_id}.")


def _parse_inline_modifiers(
    cfg: BridgeRuntimeConfig,
    raw_text: str,
    base_mode: str,
    base_workspace: str,
    base_model: str,
    allow_mode_token: bool = True,
) -> tuple[str | None, str, str, str, bool, bool, str]:
    mode = base_mode
    ws = base_workspace
    model_key = base_model
    explicit_ws = False
    explicit_mode = False
    remaining = raw_text.strip()

    while remaining:
        m = re.match(r"^(\S+)(\s+.*)?$", remaining, re.DOTALL)
        if not m:
            break
        tok = m.group(1)
        tail = (m.group(2) or "").lstrip(" \t")
        if tail.startswith("\n"):
            tail = tail[1:]
        low = tok.lower()
        if allow_mode_token and low in {"plan", "work"} and tail.strip():
            if low == "work" and not cfg.allow_write:
                return _write_blocked_message(cfg), mode, ws, model_key, False, False, ""
            mode = low
            explicit_mode = True
            remaining = tail
        elif tok.startswith("@") and len(tok) > 1:
            cand = tok[1:].lower()
            if cand not in cfg.workspaces:
                avail = ", ".join(sorted(cfg.workspaces.keys()))
                return (
                    _msg(cfg, f"Workspace `{cand}` not found. Available: {avail}", f"Воркспейс `{cand}` не найден. Доступно: {avail}"),
                    mode,
                    ws,
                    model_key,
                    False,
                    False,
                    "",
                )
            ws = cand
            explicit_ws = True
            remaining = tail
        elif tok.startswith("!") and len(tok) > 1:
            mk = tok[1:].lower()
            if mk not in DEFAULT_MODELS:
                avail_m = ", ".join(DEFAULT_MODELS.keys())
                return (
                    _msg(cfg, f"Unknown model `{mk}`. Available: {avail_m}", f"Неизвестная модель `{mk}`. Доступно: {avail_m}"),
                    mode,
                    ws,
                    model_key,
                    False,
                    False,
                    "",
                )
            model_key = mk
            remaining = tail
        else:
            break

    if mode == "work" and not cfg.allow_write:
        return _write_blocked_message(cfg), mode, ws, model_key, False, False, ""

    return None, mode, ws, model_key, explicit_ws, explicit_mode, remaining.strip()


def _extract_explicit_branch(text: str) -> tuple[str, str]:
    m_trail = TRAILING_BRANCH_RE.search(text)
    if m_trail:
        jid = m_trail.group(1) or m_trail.group(2)
        return jid, text[: m_trail.start()].rstrip(" |-\t\n")
    m_lead = LEADING_HASH_RE.match(text)
    if m_lead:
        return m_lead.group(1), m_lead.group(2).strip()
    return "", text


def _spawn_job(
    cfg: BridgeRuntimeConfig,
    scope_key: str,
    thread_id: str,
    topic_name: str,
    backend: str,
    mode: str,
    workspace_name: str,
    model_key: str,
    prompt: str,
    attachments: list[str],
    voice_attachments: list[str],
    conv_id: str,
    parent_id: str,
    spawn_env: Mapping[str, str] | None = None,
) -> str:
    if mode != "plan" and not cfg.allow_write:
        return _write_blocked_message(cfg)

    running = [j for j in list_all_jobs(cfg) if _job_is_busy(j)]
    if len(running) >= cfg.max_concurrent:
        ids = ", ".join(f"#{j['id']}" for j in running)
        return _msg(
            cfg,
            f"Already running {len(running)} jobs ({ids}). Wait or send `/stop`.",
            f"Уже выполняются {len(running)} задачи ({ids}). Дождитесь завершения или отправьте `/stop`.",
        )

    now_ts = time.time()
    jobs_root = cfg.state_dir / "jobs"
    with state_lock(cfg.state_dir):
        jobs_root.mkdir(parents=True, exist_ok=True)
        state = load_state_unlocked(cfg)
        scope = _ensure_scope_unlocked(cfg, state, scope_key, topic_name)

        candidate = max(1, int(state.get("next_id", 1)))
        while True:
            job_id = str(candidate)
            job_dir = jobs_root / job_id
            try:
                job_dir.mkdir(parents=False, exist_ok=False)
                (job_dir / "out").mkdir(exist_ok=True)
                break
            except FileExistsError:
                candidate += 1

        prev_active = str(scope.get("active_job_id") or "")
        prev_ts = float(scope.get("active_updated_ts") or 0.0)
        prev_force = bool(scope.get("force_new"))
        prev_last = str(state.get("last_job_id") or "")
        expected_scope_backend = "openai_local" if scope.get("target") == "qwen" else cfg.backend
        tracks_scope_session = backend == expected_scope_backend

        state["next_id"] = candidate + 1
        if tracks_scope_session:
            scope["active_job_id"] = job_id
            scope["active_updated_ts"] = now_ts
            scope["force_new"] = False
            scope["workspace"] = workspace_name
            if scope_key == "main":
                state["last_job_id"] = job_id
        save_state_unlocked(cfg, state)

    cwd = cfg.workspaces[workspace_name]
    if backend == "openai_local":
        model_id = cfg.openai_model
        model_label = f"openai_local ({cfg.openai_model})"
    else:
        model_id, model_label = DEFAULT_MODELS.get(model_key, DEFAULT_MODELS["neon"])

    job_data: dict[str, Any] = {
        "id": job_id,
        "parent_id": parent_id,
        "scope_key": scope_key,
        "thread_id": thread_id,
        "created_at": utc_now_str(),
        "created_ts": now_ts,
        "status": "starting",
        "backend": backend,
        "workspace": workspace_name,
        "cwd": str(cwd),
        "model_key": model_key,
        "model_id": model_id,
        "model_label": model_label,
        "mode": mode,
        "conversation_id": conv_id,
        "attachments": attachments,
        "voice_attachments": voice_attachments,
        "prompt": prompt,
        "timeout": cfg.job_timeout_sec,
        "pid": None,
        "pgid": None,
        "child_pgid": None,
        "prev_active_job_id": prev_active,
        "prev_active_updated_ts": prev_ts,
        "prev_last_job_id": prev_last,
    }
    save_job_json(job_dir, job_data)

    child_env = dict(os.environ if spawn_env is None else spawn_env)
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    child_env["TELEGRAM_BRIDGE_STATE_DIR"] = str(cfg.state_dir)

    runner_path = Path(cfg.runner_bin)
    if runner_path.suffix == ".py":
        argv = [sys.executable, "-B", str(runner_path), job_id]
    else:
        argv = [str(runner_path), job_id]

    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        threading.Thread(target=proc.wait, daemon=True).start()
        _attach_spawned_runner_pid(job_dir, proc.pid)
    except Exception as exc:
        safe_exc = mask_token(str(exc), cfg.bot_token)

        def _mark_spawn_error(cur: dict[str, Any]) -> None:
            cur["status"] = "error"
            cur["error"] = safe_exc
            cur["pid"] = None

        update_job_json(job_dir, _mark_spawn_error)
        if tracks_scope_session:
            with state_lock(cfg.state_dir):
                st_rb = load_state_unlocked(cfg)
                sc_rb = _ensure_scope_unlocked(cfg, st_rb, scope_key, topic_name)
                sc_rb["active_job_id"] = prev_active
                sc_rb["active_updated_ts"] = prev_ts
                sc_rb["force_new"] = prev_force
                if scope_key == "main":
                    st_rb["last_job_id"] = prev_last
                save_state_unlocked(cfg, st_rb)
        return _msg(cfg, f"Failed to start job #{job_id}: {safe_exc}", f"Не удалось запустить задачу #{job_id}: {safe_exc}")

    preview = prompt[:150] + ("..." if len(prompt) > 150 else "") if prompt else ("(voice)" if cfg.lang == "en" else "(голосовое)")
    if cfg.lang == "ru":
        branch_info = f"продолжение #{parent_id}" if parent_id else "новая ветка"
        return (
            f"Задача #{job_id} ({branch_info})\n"
            f"Воркспейс: `{workspace_name}` · Модель: {model_label} · Режим: `{mode}`\n"
            f"Задание: {preview}\n"
            "Отмена: `/stop` · Новая ветка: `/new`"
        )
    branch_en = f"continuing #{parent_id}" if parent_id else "new branch"
    return (
        f"Job #{job_id} ({branch_en})\n"
        f"Workspace: `{workspace_name}` · Model: {model_label} · Mode: `{mode}`\n"
        f"Task: {preview}\n"
        "Cancel: `/stop` · Fresh branch: `/new`"
    )


def _dispatch_task(
    cfg: BridgeRuntimeConfig,
    scope_key: str,
    thread_id: str,
    topic_name: str,
    reply_job_id: str,
    raw_text: str,
    force_new: bool = False,
    forced_mode: str | None = None,
    forced_backend: str | None = None,
    explicit_resume_id: str = "",
    allow_voice_only: bool = False,
    spawn_env: Mapping[str, str] | None = None,
) -> str:
    if forced_mode == "work" and not cfg.allow_write:
        return _write_blocked_message(cfg)

    with state_lock(cfg.state_dir):
        state = load_state_unlocked(cfg)
        scope = dict(_ensure_scope_unlocked(cfg, state, scope_key, topic_name))
        save_state_unlocked(cfg, state)

    text = raw_text.strip()
    explicit_new = force_new or bool(scope.get("force_new"))

    if not explicit_resume_id:
        m_new = LEADING_NEW_PREFIX_RE.match(text)
        if m_new:
            explicit_new = True
            text = m_new.group(1).strip()

    inline_id, text = _extract_explicit_branch(text)
    target_resume_id = explicit_resume_id or inline_id

    base_mode = forced_mode or str(scope.get("mode") or cfg.default_mode)
    if not cfg.allow_write:
        base_mode = "plan"
    base_ws = str(scope.get("workspace") or cfg.default_workspace)
    base_model = str(scope.get("model") or "neon")

    err, mode, ws_name, model_key, explicit_ws, explicit_mode, prompt = _parse_inline_modifiers(
        cfg,
        text,
        base_mode,
        base_ws,
        base_model,
        allow_mode_token=(forced_mode is None),
    )
    if err:
        return err
    if forced_mode is not None:
        mode = forced_mode
        if mode != "plan" and not cfg.allow_write:
            return _write_blocked_message(cfg)

    has_explicit_mode = (forced_mode is not None) or explicit_mode
    default_scope_backend = "openai_local" if scope.get("target") == "qwen" else cfg.backend
    chosen_backend = forced_backend or default_scope_backend
    parent_id = ""
    conv_id = ""

    if target_resume_id:
        prev = load_job(cfg, target_resume_id)
        if not prev:
            return _msg(cfg, f"Job #{target_resume_id} not found.", f"Задача #{target_resume_id} не найдена.")
        if _job_is_busy(prev):
            return _msg(
                cfg,
                f"Job #{target_resume_id} is still running. Wait or use `/new <task>`.",
                f"Задача #{target_resume_id} ещё выполняется. Дождитесь ответа или используйте `/new <задача>`.",
            )
        if not has_explicit_mode:
            if prev.get("mode") == "work" and not cfg.allow_write:
                return _write_blocked_message(cfg)
            if prev.get("mode") in {"plan", "work"}:
                mode = str(prev["mode"])
        if not prev.get("conversation_id"):
            return _msg(
                cfg,
                f"Job #{target_resume_id} has no saved session ID. Start fresh with `/new <task>`.",
                f"У задачи #{target_resume_id} нет сохранённой сессии. Начните новую через `/new <задача>`.",
            )
        prev_backend = str(prev.get("backend") or cfg.backend)
        if not forced_backend:
            chosen_backend = prev_backend
        if chosen_backend == prev_backend:
            parent_id = target_resume_id
            conv_id = str(prev["conversation_id"])
        if not explicit_ws and prev.get("workspace") in cfg.workspaces:
            ws_name = str(prev["workspace"])
    elif reply_job_id and not explicit_new:
        prev = load_job(cfg, reply_job_id)
        if not prev:
            return _msg(cfg, f"Replied job #{reply_job_id} not found.", f"Задача #{reply_job_id} из ответа не найдена.")
        if _job_is_busy(prev):
            return _msg(cfg, f"Job #{reply_job_id} is still running.", f"Задача #{reply_job_id} ещё выполняется.")
        if not has_explicit_mode:
            if prev.get("mode") == "work" and not cfg.allow_write:
                return _write_blocked_message(cfg)
            if prev.get("mode") in {"plan", "work"}:
                mode = str(prev["mode"])
        prev_backend = str(prev.get("backend") or cfg.backend)
        if not forced_backend:
            chosen_backend = prev_backend
        if prev.get("conversation_id") and chosen_backend == prev_backend:
            parent_id = reply_job_id
            conv_id = str(prev["conversation_id"])
        if not explicit_ws and prev.get("workspace") in cfg.workspaces:
            ws_name = str(prev["workspace"])
    elif not explicit_new:
        active_id = str(scope.get("active_job_id") or "")
        if active_id:
            prev = load_job(cfg, active_id)
            if prev:
                prev_backend = str(prev.get("backend") or cfg.backend)
                if prev_backend == chosen_backend:
                    if _job_is_busy(prev):
                        return _msg(
                            cfg,
                            f"Job #{active_id} is still running. Wait, send `/stop`, or start parallel `/new <task>`.",
                            f"Задача #{active_id} ещё выполняется. Дождитесь ответа, отправьте `/stop` или `/new <задача>`.",
                        )
                    is_topic = scope_key.startswith("topic:")
                    last_ts = max(float(scope.get("active_updated_ts") or 0.0), float(prev.get("finished_ts") or prev.get("created_ts") or 0.0))
                    not_expired = is_topic or cfg.auto_continue_hours <= 0 or (last_ts > 0 and (time.time() - last_ts) <= cfg.auto_continue_hours * 3600)
                    if (
                        prev.get("status") == "done"
                        and not (explicit_ws and ws_name != prev.get("workspace"))
                        and prev.get("conversation_id")
                        and not_expired
                    ):
                        if prev.get("mode") == "work" and not cfg.allow_write:
                            parent_id = ""
                            conv_id = ""
                        else:
                            parent_id = active_id
                            conv_id = str(prev["conversation_id"])
                            if not explicit_ws and prev.get("workspace") in cfg.workspaces:
                                ws_name = str(prev["workspace"])

    running = [j for j in list_all_jobs(cfg) if _job_is_busy(j)]
    if len(running) >= cfg.max_concurrent:
        ids = ", ".join(f"#{j['id']}" for j in running)
        return _msg(
            cfg,
            f"Already running {len(running)} jobs ({ids}). Wait or send `/stop`.",
            f"Уже выполняются {len(running)} задачи ({ids}). Дождитесь завершения или отправьте `/stop`.",
        )

    attachments, voice_attachments = consume_staged_files(cfg, include_voice=True)
    if not prompt and not voice_attachments and not allow_voice_only:
        return _msg(cfg, "Please provide a task prompt or voice message.", "Напишите текст задачи или отправьте голосовое сообщение.")

    return _spawn_job(
        cfg=cfg,
        scope_key=scope_key,
        thread_id=thread_id,
        topic_name=topic_name,
        backend=chosen_backend,
        mode=mode,
        workspace_name=ws_name,
        model_key=model_key,
        prompt=prompt,
        attachments=attachments,
        voice_attachments=voice_attachments,
        conv_id=conv_id,
        parent_id=parent_id,
        spawn_env=spawn_env,
    )


def extract_reply_job_id_from_text(reply_to_text: str) -> str:
    if not reply_to_text:
        return ""
    m = REPLY_JOB_RE.search(reply_to_text)
    return m.group(1) if m else ""


def handle_owner_text(
    cfg: BridgeRuntimeConfig,
    text: str,
    thread_id: str = "",
    topic_name: str = "",
    reply_to_text: str = "",
    attachments: list[str] | None = None,
    voice_attachments: list[str] | None = None,
    spawn_env: Mapping[str, str] | None = None,
) -> str:
    scope_key = _scope_key(thread_id)
    reply_job_id = extract_reply_job_id_from_text(reply_to_text)
    cleaned = (text or "").strip()

    reg_in = list(attachments or [])
    voice_in = list(voice_attachments or [])
    if reg_in or voice_in:
        stage_inbound_files(cfg, reg_in, voice_in, direct=bool(cleaned))

    with state_lock(cfg.state_dir):
        state = load_state_unlocked(cfg)
        scope = dict(_ensure_scope_unlocked(cfg, state, scope_key, topic_name))
        save_state_unlocked(cfg, state)

    if not cleaned:
        if voice_in:
            return _dispatch_task(
                cfg=cfg,
                scope_key=scope_key,
                thread_id=thread_id,
                topic_name=topic_name,
                reply_job_id=reply_job_id,
                raw_text="",
                allow_voice_only=True,
                spawn_env=spawn_env,
            )
        if reg_in:
            return _msg(
                cfg,
                f"Staged {len(reg_in)} attachment(s) for 10 minutes. Send your instructions in the next message.",
                f"Сохранено вложений: {len(reg_in)} (ждут 10 мин). Напишите следующим сообщением, что с ними сделать.",
            )
        return _format_help(cfg, scope, scope_key)

    parts = cleaned.split()
    first = parts[0].lower().split("@")[0]
    rest = cleaned.split(None, 1)[1].strip() if len(parts) > 1 else ""

    if first in {"/help", "/start", "help", "?"}:
        return _format_help(cfg, scope, scope_key)

    if first in {"/q", "/qwen"}:
        if not rest and not reg_in and not voice_in:
            return _msg(cfg, "Usage: `/q <question>`", "Формат: `/q <вопрос>`")
        return _dispatch_task(
            cfg=cfg,
            scope_key=scope_key,
            thread_id=thread_id,
            topic_name=topic_name,
            reply_job_id=reply_job_id,
            raw_text=rest or "Inspect attachment.",
            forced_mode="plan",
            forced_backend="openai_local",
            spawn_env=spawn_env,
        )

    if first == "/work":
        if not cfg.allow_write:
            return _write_blocked_message(cfg)
        if not rest:
            return _msg(cfg, "Usage: `/work <task>`", "Формат: `/work <задача>`")
        return _dispatch_task(
            cfg=cfg,
            scope_key=scope_key,
            thread_id=thread_id,
            topic_name=topic_name,
            reply_job_id=reply_job_id,
            raw_text=rest,
            forced_mode="work",
            spawn_env=spawn_env,
        )

    if first == "/plan":
        if not rest:
            return _msg(cfg, "Usage: `/plan <task>`", "Формат: `/plan <задача>`")
        return _dispatch_task(
            cfg=cfg,
            scope_key=scope_key,
            thread_id=thread_id,
            topic_name=topic_name,
            reply_job_id=reply_job_id,
            raw_text=rest,
            forced_mode="plan",
            spawn_env=spawn_env,
        )

    if first == "/mode":
        if not rest:
            return _msg(
                cfg,
                f"Current mode: `{scope.get('mode')}` · target: `{scope.get('target')}` (AGENT_ALLOW_WRITE={'1' if cfg.allow_write else '0'}).",
                f"Текущий режим: `{scope.get('mode')}` · цель: `{scope.get('target')}` (AGENT_ALLOW_WRITE={'1' if cfg.allow_write else '0'}).",
            )
        arg_m = rest.split()[0].lower()
        if arg_m == "work":
            if not cfg.allow_write:
                return _write_blocked_message(cfg)
            with state_lock(cfg.state_dir):
                st = load_state_unlocked(cfg)
                sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
                sc["mode"] = "work"
                save_state_unlocked(cfg, st)
            return _msg(cfg, "Switched default mode to `work`.", "Включён режим `work`.")
        if arg_m == "plan":
            with state_lock(cfg.state_dir):
                st = load_state_unlocked(cfg)
                sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
                sc["mode"] = "plan"
                save_state_unlocked(cfg, st)
            return _msg(cfg, "Switched default mode to read-only `plan`.", "Включён read-only режим `plan`.")
        if arg_m in {"qwen", "openai_local"}:
            with state_lock(cfg.state_dir):
                st = load_state_unlocked(cfg)
                sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
                sc["target"] = "qwen"
                if scope_key == "main":
                    st["default_target"] = "qwen"
                save_state_unlocked(cfg, st)
            return _msg(cfg, "Switched chat target to async `qwen` (`openai_local`).", "Включён режим `qwen` (`openai_local`).")
        if arg_m in {"agy", "agent"}:
            with state_lock(cfg.state_dir):
                st = load_state_unlocked(cfg)
                sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
                sc["target"] = "agent"
                if scope_key == "main":
                    st["default_target"] = "agent"
                save_state_unlocked(cfg, st)
            return _msg(cfg, "Switched chat target to primary coding agent.", "Включён основной агент по умолчанию.")
        return _msg(cfg, "Valid modes: `/mode plan`, `/mode work`, `/mode agy`, `/mode qwen`.", "Доступные режимы: `/mode plan`, `/mode work`, `/mode agy`, `/mode qwen`.")

    if first in {"/new", "/reset"}:
        if not rest:
            with state_lock(cfg.state_dir):
                st = load_state_unlocked(cfg)
                sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
                sc["force_new"] = True
                sc["active_job_id"] = ""
                save_state_unlocked(cfg, st)
            return _msg(cfg, "Branch context reset. Next message starts a fresh session.", "Контекст сброшен - следующее сообщение откроет новую ветку.")
        return _dispatch_task(
            cfg=cfg,
            scope_key=scope_key,
            thread_id=thread_id,
            topic_name=topic_name,
            reply_job_id="",
            raw_text=rest,
            force_new=True,
            spawn_env=spawn_env,
        )

    if first == "/cd":
        avail = ", ".join(sorted(cfg.workspaces.keys()))
        if not rest:
            return _msg(
                cfg,
                f"Current workspace: `{scope.get('workspace')}`. Available: {avail}",
                f"Текущий воркспейс: `{scope.get('workspace')}`. Доступно: {avail}",
            )
        target_ws = rest.split()[0].lower()
        if target_ws not in cfg.workspaces:
            return _msg(
                cfg,
                f"Workspace `{target_ws}` not found. Available: {avail}",
                f"Воркспейс `{target_ws}` не найден. Доступно: {avail}",
            )
        with state_lock(cfg.state_dir):
            st = load_state_unlocked(cfg)
            sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
            if sc.get("workspace") != target_ws:
                sc["force_new"] = True
            sc["workspace"] = target_ws
            if scope_key == "main":
                st["default_workspace"] = target_ws
            save_state_unlocked(cfg, st)
        return _msg(cfg, f"Active workspace set to `{target_ws}`.", f"Выбран воркспейс `{target_ws}`.")

    if first in {"/m", "/model"}:
        if not rest:
            cur = scope.get("model", "neon")
            lines = [f"• `{k}` -> {v[1]}" + (" *" if k == cur else "") for k, v in DEFAULT_MODELS.items()]
            return _msg(cfg, "Available models:\n" + "\n".join(lines), "Доступные модели:\n" + "\n".join(lines))
        mk = rest.split()[0].lower()
        if mk not in DEFAULT_MODELS:
            return _msg(cfg, "Unknown model alias.", "Неизвестный алиас модели.")
        with state_lock(cfg.state_dir):
            st = load_state_unlocked(cfg)
            sc = _ensure_scope_unlocked(cfg, st, scope_key, topic_name)
            sc["model"] = mk
            if scope_key == "main":
                st["default_model"] = mk
            save_state_unlocked(cfg, st)
        return _msg(cfg, f"Model set to `{mk}` ({DEFAULT_MODELS[mk][1]}).", f"Выбрана модель `{mk}` ({DEFAULT_MODELS[mk][1]}).")

    if first in {"/get", "/file"}:
        return _handle_get_file(cfg, rest, thread_id=thread_id)

    if first in {"/jobs", "/status"}:
        jobs = list_all_jobs(cfg)[:8]
        if not jobs:
            return _msg(cfg, "No jobs recorded yet.", "Задач пока не было.")
        lines = []
        for j in jobs:
            pr = (j.get("prompt") or "(voice)").replace("\n", " ")[:60]
            lines.append(f"• #{j['id']} [{j.get('status')}] {j.get('workspace')} · {j.get('mode')} - {pr}")
        return ("\n".join(lines))

    if first == "/show":
        jid = rest.split()[0].lstrip("#") if (rest and rest.split()[0].lstrip("#").isdigit()) else str(scope.get("active_job_id") or "")
        if not jid:
            return _msg(cfg, "Usage: `/show <ID>`", "Формат: `/show <ID>`")
        job = load_job(cfg, jid)
        if not job:
            return _msg(cfg, f"Job #{jid} not found.", f"Задача #{jid} не найдена.")
        rf = cfg.state_dir / "jobs" / jid / "response.md"
        if not rf.is_file():
            return _msg(cfg, f"Job #{jid} ({job.get('status')}): no output yet.", f"Задача #{jid} ({job.get('status')}): ответа пока нет.")
        body = rf.read_text(encoding="utf-8").strip()
        if len(body) > 3400:
            body = body[:3400] + "\n..."
        return f"#{jid} ({job.get('status')}):\n\n{body}"

    if first == "/stop":
        if rest.lower() == "all":
            running = [j for j in list_all_jobs(cfg) if _job_is_busy(j)]
            if not running:
                return _msg(cfg, "No running jobs.", "Нет выполняющихся задач.")
            msgs = [stop_single_job(cfg, str(j["id"]))[1] for j in running]
            return "\n".join(msgs)
        if rest and rest.split()[0].lstrip("#").isdigit():
            target_id = rest.split()[0].lstrip("#")
            return stop_single_job(cfg, target_id)[1]
        cand_id = str(scope.get("active_job_id") or "")
        cand_job = load_job(cfg, cand_id) if cand_id else None
        if cand_job and _job_is_busy(cand_job):
            return stop_single_job(cfg, cand_id)[1]
        running = [j for j in list_all_jobs(cfg) if _job_is_busy(j)]
        if not running:
            return _msg(cfg, "No running jobs.", "Нет выполняющихся задач.")
        if len(running) > 1:
            ids = ", ".join(f"#{j['id']}" for j in running)
            return _msg(cfg, f"Multiple jobs running ({ids}). Specify `/stop <ID>` or `/stop all`.", f"Идут несколько задач ({ids}). Укажите `/stop <ID>` или `/stop all`.")
        return stop_single_job(cfg, str(running[0]["id"]))[1]

    if first in {"/r", "/resume"}:
        tokens = cleaned.split(None, 2)
        if len(tokens) < 3 or not tokens[1].lstrip("#").isdigit():
            return _msg(cfg, "Usage: `/r <ID> <follow-up>`", "Формат: `/r <ID> <уточнение>`")
        return _dispatch_task(
            cfg=cfg,
            scope_key=scope_key,
            thread_id=thread_id,
            topic_name=topic_name,
            reply_job_id="",
            raw_text=tokens[2].strip(),
            explicit_resume_id=tokens[1].lstrip("#"),
            spawn_env=spawn_env,
        )

    if first == "/agy":
        if not rest:
            return _format_help(cfg, scope, scope_key)
        return _dispatch_task(
            cfg=cfg,
            scope_key=scope_key,
            thread_id=thread_id,
            topic_name=topic_name,
            reply_job_id=reply_job_id,
            raw_text=rest,
            forced_backend=cfg.backend,
            spawn_env=spawn_env,
        )

    return _dispatch_task(
        cfg=cfg,
        scope_key=scope_key,
        thread_id=thread_id,
        topic_name=topic_name,
        reply_job_id=reply_job_id,
        raw_text=cleaned,
        spawn_env=spawn_env,
    )
