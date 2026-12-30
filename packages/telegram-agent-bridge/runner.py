#!/usr/bin/env python3
"""Asynchronous background job runner for `agy`, `openai_local`, and `custom_argv` backends.

Security & reliability invariants:
  - Acquires per-job `job.lock` (`fcntl.flock`) and immediately honors `cancel.flag` before
    starting STT or the agent process.
  - Enforces a second-line-of-defense write check: refuses any `mode != "plan"` execution
    with `exit 78` if `AGENT_ALLOW_WRITE != "1"`.
  - Runs `agy` in `plan` mode with `--mode plan` and strictly WITHOUT `command(*)` or `write_file`
    (`read_file` scoped exclusively to `[cwd, inbox_dir, out_dir]`).
  - Executes STT and agent subprocesses in isolated process groups (`start_new_session=True`),
    escalating `SIGTERM -> grace -> SIGKILL` via `os.killpg` on cancellation or timeout.
  - Delivers replies with 3 retries + backoff, automatic plain-text fallback on `HTTP 400`,
    paragraph-aware chunking, and `sendDocument` for files or responses `> 10 MiB`.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Mapping
from pathlib import Path
from typing import Any

if __package__:
    from . import bridge, stt
else:
    _SELF_DIR = str(Path(__file__).resolve().parent)
    if _SELF_DIR not in sys.path:
        sys.path.insert(0, _SELF_DIR)
    import bridge
    import stt

SEND_FILE_RE = re.compile(r"^\s*SEND_FILE:\s*(.+?)\s*$", re.MULTILINE)
MAX_SEND_FILES = 10

SECRET_DENY_RULES = [
    "read_file(**/.env)",
    "read_file(**/.env.*)",
    "read_file(**/.env*)",
    "read_file(**/*.env)",
    "read_file(**/.ssh/**)",
    "read_file(**/.aws/**)",
    "read_file(**/.gnupg/**)",
    "read_file(**/.kube/**)",
    "read_file(**/.docker/**)",
    "read_file(**/.config/gh/**)",
    "read_file(**/*.pem)",
    "read_file(**/*.key)",
    "read_file(**/*.p12)",
    "read_file(**/*.pfx)",
    "read_file(**/*.kdbx)",
    "read_file(**/*secret*)",
    "read_file(**/*token*)",
    "read_file(**/*credential*)",
    "read_file(**/.npmrc)",
    "read_file(**/.pypirc)",
    "read_file(**/.netrc)",
    "read_file(**/.git-credentials)",
    "read_file(**/.pgpass)",
    "read_file(**/config.sqlite)",
    "read_file(**/auth.json)",
    "read_file(**/.credentials.json)",
]

WORK_COMMAND_DENY_RULES = [
    "command(git push)",
    "command(git merge)",
    "command(git rebase)",
    "command(git cherry-pick)",
    "command(git reset --hard)",
    "command(gh pr merge)",
    "command(gh repo create)",
    "command(npm publish)",
    "command(rm -rf /)",
    "command(sudo)",
    "command(systemctl)",
]


def build_agy_command(
    cfg: bridge.BridgeRuntimeConfig,
    mode: str,
    model_id: str,
    cwd: Path,
    out_dir: Path,
    conv_id: str,
    full_prompt: str,
) -> tuple[list[str], dict[str, Any]]:
    if mode != "plan" and not cfg.allow_write:
        raise bridge.ConfigError("Write mode execution blocked because AGENT_ALLOW_WRITE != 1")

    cwd_res = cwd.resolve()
    inbox_res = (cfg.state_dir / "inbox").resolve()
    out_res = out_dir.resolve()

    if mode == "plan":
        settings_obj: dict[str, Any] = {
            "permissions": {
                "allow": [
                    f"read_file({cwd_res})",
                    f"read_file({inbox_res})",
                    f"read_file({out_res})",
                ],
                "deny": [
                    "command(*)",
                    "write_file(*)",
                    *SECRET_DENY_RULES,
                ],
            }
        }
        agy_mode_flag = "plan"
    else:
        settings_obj = {
            "permissions": {
                "allow": [
                    f"read_file({cwd_res})",
                    f"read_file({inbox_res})",
                    f"read_file({out_res})",
                    f"write_file({cwd_res})",
                    f"write_file({out_res})",
                    "command(*)",
                ],
                "deny": [
                    *SECRET_DENY_RULES,
                    *WORK_COMMAND_DENY_RULES,
                ],
            }
        }
        agy_mode_flag = "auto"

    cmd = [
        cfg.agy_bin,
        "--mode",
        agy_mode_flag,
        "--model",
        model_id,
        "--output-format",
        "json",
        "--settings",
        json.dumps(settings_obj, ensure_ascii=False),
    ]
    if conv_id:
        cmd.extend(["--conversation", conv_id])
    cmd.extend(["-p", full_prompt])
    return cmd, settings_obj


def split_text_chunks(text: str, limit: int = 3400) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return ["(empty response)"]
    if len(cleaned) <= limit:
        return [cleaned]
    chunks: list[str] = []
    remaining = cleaned
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks


def _send_single_chunk_with_retries(
    cfg: bridge.BridgeRuntimeConfig,
    chunk: str,
    thread_id: str,
    parse_mode: str | None,
    retry_delay_sec: float,
) -> bool:
    if cfg.send_cmd:
        cmd = shlex.split(cfg.send_cmd)
        for attempt in range(3):
            res = subprocess.run(cmd, input=chunk, text=True, capture_output=True, timeout=60, check=False)
            if res.returncode == 0:
                return True
            if attempt < 2:
                time.sleep(retry_delay_sec * (2**attempt))
        return False

    if not cfg.bot_token:
        return False

    current_parse_mode = parse_mode
    attempt = 0
    tried_plain_fallback = False
    while attempt < 3:
        payload: dict[str, Any] = {
            "chat_id": cfg.owner_id,
            "text": chunk,
        }
        tid = thread_id.strip()
        if tid and tid.isdigit():
            payload["message_thread_id"] = int(tid, 10)
        if current_parse_mode:
            payload["parse_mode"] = current_parse_mode

        try:
            bridge.telegram_api_json(cfg, "sendMessage", payload, timeout=30.0)
            return True
        except bridge.TelegramHttpError as exc:
            if exc.status_code == 400 and current_parse_mode and not tried_plain_fallback:
                current_parse_mode = None
                tried_plain_fallback = True
                continue
            attempt += 1
            if attempt < 3:
                wait_s = exc.retry_after if (exc.status_code == 429 and exc.retry_after > 0) else retry_delay_sec * (2 ** (attempt - 1))
                time.sleep(wait_s)
        except Exception:
            attempt += 1
            if attempt < 3:
                time.sleep(retry_delay_sec * (2 ** (attempt - 1)))
    return False


def deliver_file_attachment(
    cfg: bridge.BridgeRuntimeConfig,
    file_path: Path,
    thread_id: str = "",
    caption: str = "",
    retry_delay_sec: float = 0.5,
) -> bool:
    if cfg.send_cmd:
        cmd = shlex.split(cfg.send_cmd)
        for attempt in range(3):
            res = subprocess.run(cmd, input=f"MEDIA:{file_path}\n", text=True, capture_output=True, timeout=90, check=False)
            if res.returncode == 0:
                return True
            if attempt < 2:
                time.sleep(retry_delay_sec * (2**attempt))
        return False

    if not cfg.bot_token:
        return False

    size = file_path.stat().st_size
    is_small_photo = file_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} and size <= bridge.SEND_DOC_THRESHOLD_BYTES
    method = "sendPhoto" if is_small_photo else "sendDocument"
    field = "photo" if is_small_photo else "document"

    for attempt in range(3):
        try:
            bridge.telegram_api_multipart_file(
                cfg,
                method=method,
                field_name=field,
                file_path=file_path,
                thread_id=thread_id,
                caption=caption,
            )
            return True
        except bridge.TelegramHttpError as exc:
            if exc.status_code == 400 and method == "sendPhoto":
                method = "sendDocument"
                field = "document"
                continue
            if attempt < 2:
                time.sleep(retry_delay_sec * (2**attempt))
        except Exception:
            if attempt < 2:
                time.sleep(retry_delay_sec * (2**attempt))
    return False


def deliver_text_response(
    cfg: bridge.BridgeRuntimeConfig,
    text: str,
    thread_id: str = "",
    parse_mode: str | None = None,
    out_dir: Path | None = None,
    job_id: str = "",
    retry_delay_sec: float = 0.5,
) -> bool:
    encoded = text.encode("utf-8")
    if len(encoded) > bridge.SEND_DOC_THRESHOLD_BYTES:
        target_dir = out_dir if out_dir is not None else cfg.state_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        doc_path = target_dir / f"response-{job_id or int(time.time())}.md"
        doc_path.write_bytes(encoded[: bridge.MAX_SEND_BYTES])
        caption = (
            f"Ответ #{job_id} превышает 10 МБ и отправлен файлом."
            if cfg.lang == "ru"
            else f"Response #{job_id} exceeds 10 MiB and is attached as a document."
        )
        return deliver_file_attachment(cfg, doc_path, thread_id=thread_id, caption=caption, retry_delay_sec=retry_delay_sec)

    chunks = split_text_chunks(text, limit=3400)
    all_ok = True
    for chunk in chunks:
        if not _send_single_chunk_with_retries(cfg, chunk, thread_id, parse_mode, retry_delay_sec):
            all_ok = False
    return all_ok


def extract_safe_send_files(
    cfg: bridge.BridgeRuntimeConfig,
    text: str,
    out_dir: Path,
) -> tuple[str, list[Path]]:
    found: list[Path] = []
    seen: set[str] = set()

    def try_add(raw_str: str) -> None:
        cleaned = raw_str.strip().strip("`\"'<>")
        if cleaned.startswith("file://"):
            cleaned = cleaned[7:]
        cand = Path(cleaned).expanduser()
        if bridge.is_safe_send_path(cand, cfg.workspaces, extra_out_dir=out_dir):
            rp = str(cand.resolve())
            if rp not in seen:
                seen.add(rp)
                found.append(Path(rp))

    for match in SEND_FILE_RE.finditer(text):
        try_add(match.group(1))

    clean_text = SEND_FILE_RE.sub("", text).strip()
    if out_dir.is_dir():
        for entry in sorted(out_dir.iterdir()):
            if entry.is_file():
                try_add(str(entry))

    return clean_text, found[:MAX_SEND_FILES]


def parse_agy_json_output(stdout_text: str) -> dict[str, Any] | None:
    lines = [ln.strip() for ln in stdout_text.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if ln.startswith("{") and ln.endswith("}"):
            try:
                parsed = json.loads(ln)
                if isinstance(parsed, dict) and ("status" in parsed or "response" in parsed or "error" in parsed):
                    return parsed
            except ValueError:
                continue
    try:
        whole = json.loads(stdout_text)
        return whole if isinstance(whole, dict) else None
    except ValueError:
        return None


def _sync_job_fields(job_dir: Path, job: dict[str, Any], updates: Mapping[str, Any]) -> dict[str, Any]:
    job.update(updates)

    def _apply(cur: dict[str, Any]) -> None:
        cur.update(updates)

    latest = bridge.update_job_json(job_dir, _apply)
    if isinstance(latest, dict):
        job.clear()
        job.update(latest)
    return job


def _drain_pipe_chunks(stream: Any, chunks: list[str]) -> None:
    if stream is None:
        return
    try:
        while True:
            piece = stream.read(16384)
            if not piece:
                break
            chunks.append(piece)
    except (OSError, ValueError):
        return
    finally:
        try:
            stream.close()
        except OSError:
            return


def _run_managed_subprocess(
    argv: list[str],
    cwd: Path,
    job_dir: Path,
    job: dict[str, Any],
    timeout_sec: int,
    grace_sec: float,
    cancel_check_fn: Any,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str, str, bool, bool]:
    """Spawns a subprocess in its own process group, draining stdout/stderr concurrently while polling."""
    child_env = {**os.environ, **extra_env} if extra_env is not None else None
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        spawn_rc = 127 if isinstance(exc, FileNotFoundError) else 126
        return spawn_rc, "", f"Failed to execute {argv[0]!r}: {exc}", False, False

    out_chunks: list[str] = []
    err_chunks: list[str] = []
    t_out = threading.Thread(target=_drain_pipe_chunks, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_pipe_chunks, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    _sync_job_fields(job_dir, job, {"child_pgid": proc.pid})

    deadline = time.monotonic() + max(1, timeout_sec)
    timed_out = False
    cancelled = False

    try:
        while proc.poll() is None:
            if cancel_check_fn():
                cancelled = True
                bridge.terminate_process_group(proc.pid, grace_sec=grace_sec)
                break
            if time.monotonic() >= deadline:
                timed_out = True
                bridge.terminate_process_group(proc.pid, grace_sec=grace_sec)
                break
            time.sleep(0.04)

        try:
            proc.wait(timeout=max(2.0, grace_sec + 1.0))
        except subprocess.TimeoutExpired:
            bridge.terminate_process_group(proc.pid, grace_sec=0.1)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                cancelled = cancelled or False
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
    finally:
        _sync_job_fields(job_dir, job, {"child_pgid": None})

    rc = proc.returncode if proc.returncode is not None else 1
    return rc, "".join(out_chunks), "".join(err_chunks), timed_out, cancelled


def _build_openai_local_helper_argv(
    cfg: bridge.BridgeRuntimeConfig,
    job_dir: Path,
    parent_id: str,
    prompt: str,
) -> list[str]:
    history: list[dict[str, str]] = []
    if parent_id:
        prev_hist_file = cfg.state_dir / "jobs" / parent_id / "openai_messages.json"
        if prev_hist_file.is_file():
            try:
                loaded = json.loads(prev_hist_file.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    history = [m for m in loaded if isinstance(m, dict) and "role" in m and "content" in m][-20:]
            except (OSError, ValueError):
                history = []
    history.append({"role": "user", "content": prompt})
    req_file = job_dir / "openai_request.json"
    req_bytes = json.dumps(
        {
            "url": f"{cfg.openai_base_url}/chat/completions",
            "model": cfg.openai_model,
            "messages": history,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req_fd = os.open(req_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(req_fd, "wb") as req_fp:
        os.fchmod(req_fp.fileno(), 0o600)
        req_fp.write(req_bytes)

    helper_script = (
        "import json, os, sys, urllib.request\n"
        "from pathlib import Path\n"
        "req_data = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "api_key = os.environ.get('OPENAI_LOCAL_API_KEY', 'local-empty')\n"
        "payload = json.dumps({'model': req_data['model'], 'messages': req_data['messages']}).encode('utf-8')\n"
        "req = urllib.request.Request(\n"
        "    req_data['url'],\n"
        "    data=payload,\n"
        "    headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + api_key},\n"
        "    method='POST',\n"
        ")\n"
        "with urllib.request.urlopen(req, timeout=float(sys.argv[2])) as resp:\n"
        "    body = json.loads(resp.read().decode('utf-8', 'replace'))\n"
        "choice = ((body.get('choices') or [{}])[0].get('message') or {}).get('content') or ''\n"
        "hist = list(req_data['messages']) + [{'role': 'assistant', 'content': choice}]\n"
        "hist_bytes = json.dumps(hist, ensure_ascii=False).encode('utf-8')\n"
        "hist_fd = os.open(sys.argv[3], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
        "with os.fdopen(hist_fd, 'wb') as hist_fp:\n"
        "    os.fchmod(hist_fp.fileno(), 0o600)\n"
        "    hist_fp.write(hist_bytes)\n"
        "print(json.dumps({'status': 'SUCCESS', 'conversation_id': 'openai-branch', 'response': choice}, ensure_ascii=False))\n"
    )
    return [
        sys.executable,
        "-B",
        "-c",
        helper_script,
        str(req_file),
        str(cfg.job_timeout_sec),
        str(job_dir / "openai_messages.json"),
    ]


def _build_custom_argv(
    cfg: bridge.BridgeRuntimeConfig,
    mode: str,
    prompt: str,
    cwd: Path,
    out_dir: Path,
    model_id: str,
) -> list[str]:
    template = cfg.custom_plan_argv if mode == "plan" else cfg.custom_work_argv
    if not template:
        raise bridge.ConfigError(f"Missing custom_argv configuration for mode={mode!r}")
    out: list[str] = []
    used_prompt = False
    for item in template:
        if "{prompt}" in item:
            used_prompt = True
        replaced = (
            item.replace("{prompt}", prompt)
            .replace("{cwd}", str(cwd))
            .replace("{out_dir}", str(out_dir))
            .replace("{model}", model_id)
        )
        out.append(replaced)
    if not used_prompt:
        out.append(prompt)
    return out


def update_state_on_finish(
    cfg: bridge.BridgeRuntimeConfig,
    scope_key: str,
    job_id: str,
    new_cid: str,
    finished_ts: float,
    *,
    job_backend: str = "",
    final_status: str = "done",
    prev_active_job_id: str = "",
    prev_active_updated_ts: float = 0.0,
    prev_last_job_id: str = "",
) -> None:
    loaded_job = bridge.load_job(cfg, job_id) if not job_backend else None
    effective_backend = job_backend or (str(loaded_job.get("backend") or "") if loaded_job else "") or cfg.backend

    restore_id = ""
    if final_status != "done" or not new_cid:
        if prev_active_job_id and prev_active_job_id != str(job_id):
            prev_job = bridge.load_job(cfg, prev_active_job_id)
            if prev_job and prev_job.get("status") == "done":
                restore_id = prev_active_job_id

    with bridge.state_lock(cfg.state_dir):
        st = bridge.load_state_unlocked(cfg)
        scopes = st.setdefault("scopes", {})
        sc = scopes.get(scope_key)
        expected_backend = "openai_local" if (isinstance(sc, dict) and sc.get("target") == "qwen") else cfg.backend
        if effective_backend != expected_backend:
            return

        if final_status != "done" or not new_cid:
            changed = False
            if isinstance(sc, dict) and str(sc.get("active_job_id") or "") == str(job_id):
                sc["active_job_id"] = restore_id
                sc["active_updated_ts"] = prev_active_updated_ts if restore_id else 0.0
                changed = True
            if scope_key == "main" and str(st.get("last_job_id") or "") == str(job_id):
                st["last_job_id"] = prev_last_job_id if (prev_last_job_id and prev_last_job_id != str(job_id)) else restore_id
                changed = True
            if changed:
                bridge.save_state_unlocked(cfg, st)
            return

        if scope_key == "main":
            cur_last = str(st.get("last_job_id") or "")
            if not cur_last or not cur_last.isdigit() or int(job_id) >= int(cur_last):
                st["last_job_id"] = job_id
        if isinstance(sc, dict) and not sc.get("force_new"):
            cur_act = str(sc.get("active_job_id") or "")
            if not cur_act or cur_act == job_id or (cur_act.isdigit() and int(job_id) >= int(cur_act)):
                sc["active_job_id"] = job_id
                sc["active_updated_ts"] = finished_ts
        bridge.save_state_unlocked(cfg, st)


def _safe_update_state_before_terminal(
    cfg: bridge.BridgeRuntimeConfig,
    scope_key: str,
    job_id: str,
    new_cid: str,
    finished_ts: float,
    *,
    job_backend: str,
    final_status: str,
    prev_active_job_id: str,
    prev_active_updated_ts: float,
    prev_last_job_id: str,
) -> None:
    try:
        update_state_on_finish(
            cfg,
            scope_key,
            job_id,
            new_cid,
            finished_ts,
            job_backend=job_backend,
            final_status=final_status,
            prev_active_job_id=prev_active_job_id,
            prev_active_updated_ts=prev_active_updated_ts,
            prev_last_job_id=prev_last_job_id,
        )
    except Exception as state_err:
        print(
            f"[telegram-agent-bridge] state update warning for job #{job_id}: "
            f"{bridge.mask_token(str(state_err), cfg.bot_token)}",
            file=sys.stderr,
        )


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("usage: runner.py <job_id>", file=sys.stderr)
        return 2

    try:
        cfg = bridge.load_bridge_config(os.environ, require_bot_token=False)
    except bridge.ConfigError as exc:
        print(f"[telegram-agent-bridge] runner configuration error: {exc}", file=sys.stderr)
        return bridge.EX_CONFIG

    job_id = args[0]
    job_dir = cfg.state_dir / "jobs" / job_id
    out_dir = job_dir / "out"
    job_file = job_dir / "job.json"
    cancel_flag = job_dir / "cancel.flag"

    if not job_file.is_file():
        print(f"[telegram-agent-bridge] job file not found: {job_file}", file=sys.stderr)
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    lock_fp = open(job_dir / "job.lock", "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_fp.close()
        return 1

    sig_cancelled = False

    def _on_signal(_signum: int, _frame: Any) -> None:
        nonlocal sig_cancelled
        sig_cancelled = True

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def is_cancelled() -> bool:
        return sig_cancelled or cancel_flag.exists()

    job: dict[str, Any] = {}
    thread_id = ""
    scope_key = "main"
    backend = cfg.backend
    prev_active_id = ""
    prev_active_ts = 0.0
    prev_last_id = ""
    try:
        with bridge.job_meta_lock(job_dir):
            job = json.loads(job_file.read_text(encoding="utf-8"))
        thread_id = str(job.get("thread_id") or "")
        scope_key = str(job.get("scope_key") or "main")
        backend = str(job.get("backend") or cfg.backend)
        prev_active_id = str(job.get("prev_active_job_id") or "")
        prev_active_ts = float(job.get("prev_active_updated_ts") or 0.0)
        prev_last_id = str(job.get("prev_last_job_id") or "")

        # Immediate pre-start cancellation check right after acquiring job.lock
        if is_cancelled():
            stop_ts = time.time()
            msg = f"Job #{job_id} stopped before execution." if cfg.lang == "en" else f"Задача #{job_id} остановлена до запуска."
            (job_dir / "response.md").write_text(msg + "\n", encoding="utf-8")
            _safe_update_state_before_terminal(
                cfg,
                scope_key,
                job_id,
                "",
                stop_ts,
                job_backend=backend,
                final_status="stopped",
                prev_active_job_id=prev_active_id,
                prev_active_updated_ts=prev_active_ts,
                prev_last_job_id=prev_last_id,
            )
            _sync_job_fields(
                job_dir,
                job,
                {
                    "status": "stopped",
                    "finished_at": bridge.utc_now_str(),
                    "finished_ts": stop_ts,
                    "pid": None,
                },
            )
            deliver_text_response(cfg, msg, thread_id=thread_id, out_dir=out_dir, job_id=job_id)
            return 1

        mode = str(job.get("mode") or "plan").lower()
        # Second line of defense: refuse ANY non-plan execution without AGENT_ALLOW_WRITE=1
        if mode != "plan" and not cfg.allow_write:
            err_msg = (
                f"Job #{job_id} blocked by runner security guard: mode={mode!r} requires AGENT_ALLOW_WRITE=1."
                if cfg.lang == "en"
                else f"Задача #{job_id} заблокирована защитой раннера: режим {mode!r} требует AGENT_ALLOW_WRITE=1."
            )
            err_ts = time.time()
            (job_dir / "response.md").write_text(err_msg + "\n", encoding="utf-8")
            _safe_update_state_before_terminal(
                cfg,
                scope_key,
                job_id,
                "",
                err_ts,
                job_backend=backend,
                final_status="error",
                prev_active_job_id=prev_active_id,
                prev_active_updated_ts=prev_active_ts,
                prev_last_job_id=prev_last_id,
            )
            _sync_job_fields(
                job_dir,
                job,
                {
                    "status": "error",
                    "finished_at": bridge.utc_now_str(),
                    "finished_ts": err_ts,
                    "pid": None,
                    "error": err_msg,
                },
            )
            deliver_text_response(cfg, err_msg, thread_id=thread_id, out_dir=out_dir, job_id=job_id)
            return bridge.EX_CONFIG

        _sync_job_fields(
            job_dir,
            job,
            {
                "pid": os.getpid(),
                "pgid": os.getpgrp(),
                "status": "running",
                "started_at": bridge.utc_now_str(),
            },
        )

        cwd = Path(str(job.get("cwd") or cfg.workspaces[cfg.default_workspace]))
        if not any(cwd.resolve() == ws.resolve() or cwd.resolve().is_relative_to(ws.resolve()) for ws in cfg.workspaces.values()):
            raise bridge.ConfigError(f"Job workspace {str(cwd)!r} is outside ALLOWED_WORKSPACES")

        model_id = str(job.get("model_id") or "gemini-4-neon-high")
        model_label = str(job.get("model_label") or model_id)
        ws_label = str(job.get("workspace") or cwd.name)
        prompt = str(job.get("prompt") or "").strip()
        conv_id = str(job.get("conversation_id") or "")
        parent_id = str(job.get("parent_id") or "")
        attachments = [str(a) for a in (job.get("attachments") or [])]
        voice_attachments = [str(v) for v in (job.get("voice_attachments") or [])]
        timeout_sec = int(job.get("timeout") or cfg.job_timeout_sec)

        voice_transcript = ""
        if voice_attachments:
            stt_script = Path(__file__).resolve().parent / "stt.py"
            stt_argv = [sys.executable, "-B", str(stt_script), "--lang", cfg.lang, *voice_attachments]
            rc_stt, out_stt, err_stt, stt_to, stt_canc = _run_managed_subprocess(
                stt_argv,
                cwd=cwd,
                job_dir=job_dir,
                job=job,
                timeout_sec=min(300, timeout_sec),
                grace_sec=cfg.stop_grace_sec,
                cancel_check_fn=is_cancelled,
            )
            if stt_canc or is_cancelled():
                stt_stop_ts = time.time()
                _safe_update_state_before_terminal(
                    cfg,
                    scope_key,
                    job_id,
                    "",
                    stt_stop_ts,
                    job_backend=backend,
                    final_status="stopped",
                    prev_active_job_id=prev_active_id,
                    prev_active_updated_ts=prev_active_ts,
                    prev_last_job_id=prev_last_id,
                )
                _sync_job_fields(
                    job_dir,
                    job,
                    {
                        "status": "stopped",
                        "finished_ts": stt_stop_ts,
                        "pid": None,
                    },
                )
                return 1
            stt_err_msg = ""
            if out_stt.strip():
                try:
                    stt_payload = json.loads(out_stt.strip().splitlines()[-1])
                    voice_transcript = str(stt_payload.get("text") or "").strip()
                    stt_err_msg = str(stt_payload.get("error") or "").strip()
                except ValueError:
                    stt_err_msg = err_stt.strip()[:250]
            elif stt_to:
                stt_err_msg = "STT timeout"
            else:
                stt_err_msg = (err_stt or f"STT exit {rc_stt}").strip()[:250]

            if voice_transcript:
                prompt = f"{prompt}\n{voice_transcript}".strip() if prompt else voice_transcript
                _sync_job_fields(
                    job_dir,
                    job,
                    {
                        "voice_transcript": voice_transcript,
                        "prompt": prompt,
                    },
                )
            elif not prompt:
                fail_text = (
                    f"Задача #{job_id}: не удалось распознать голос ({stt_err_msg})."
                    if cfg.lang == "ru"
                    else f"Job #{job_id}: voice transcription failed ({stt_err_msg})."
                )
                stt_fail_ts = time.time()
                (job_dir / "response.md").write_text(fail_text + "\n", encoding="utf-8")
                _safe_update_state_before_terminal(
                    cfg,
                    scope_key,
                    job_id,
                    "",
                    stt_fail_ts,
                    job_backend=backend,
                    final_status="error",
                    prev_active_job_id=prev_active_id,
                    prev_active_updated_ts=prev_active_ts,
                    prev_last_job_id=prev_last_id,
                )
                _sync_job_fields(
                    job_dir,
                    job,
                    {
                        "status": "error",
                        "error": fail_text,
                        "finished_at": bridge.utc_now_str(),
                        "finished_ts": stt_fail_ts,
                        "pid": None,
                    },
                )
                deliver_text_response(cfg, fail_text, thread_id=thread_id, out_dir=out_dir, job_id=job_id)
                return 1

        att_block = ""
        if attachments:
            att_list = "\n".join(f"- {a}" for a in attachments)
            att_block = f"\nAttached files:\n{att_list}\n"

        full_prompt = (
            f"[Telegram Job #{job_id} | mode={mode} | out_dir={out_dir}]\n"
            "To send generated files within the workspace or out_dir back to Telegram, "
            "append `SEND_FILE: /absolute/path/to/file` on its own line at the end."
            f"{att_block}\n{prompt}"
        )

        agent_extra_env: dict[str, str] | None = None
        if backend == "agy":
            agent_argv, _settings = build_agy_command(cfg, mode, model_id, cwd, out_dir, conv_id, full_prompt)
        elif backend == "openai_local":
            agent_argv = _build_openai_local_helper_argv(cfg, job_dir, parent_id, prompt)
            agent_extra_env = {"OPENAI_LOCAL_API_KEY": cfg.openai_api_key}
        elif backend == "custom_argv":
            agent_argv = _build_custom_argv(cfg, mode, prompt, cwd, out_dir, model_id)
        else:
            raise bridge.ConfigError(f"Unsupported backend: {backend}")

        t0 = time.monotonic()
        rc, stdout_text, stderr_text, timed_out, cancelled = _run_managed_subprocess(
            agent_argv,
            cwd=cwd,
            job_dir=job_dir,
            job=job,
            timeout_sec=timeout_sec,
            grace_sec=cfg.stop_grace_sec,
            cancel_check_fn=is_cancelled,
            extra_env=agent_extra_env,
        )
        elapsed = int(round(time.monotonic() - t0))
        finished_ts = time.time()

        (job_dir / "stdout.raw").write_text(stdout_text, encoding="utf-8")
        (job_dir / "stderr.raw").write_text(bridge.mask_token(stderr_text, cfg.bot_token), encoding="utf-8")

        files_to_send: list[Path] = []
        new_cid = conv_id

        if cancelled or is_cancelled():
            final_status = "stopped"
            header = f"Job #{job_id} stopped ({ws_label} · {elapsed}s)" if cfg.lang == "en" else f"Задача #{job_id} остановлена ({ws_label} · {elapsed}с)"
            body = "Execution cancelled by `/stop`." if cfg.lang == "en" else "Выполнение остановлено по команде `/stop`."
        elif timed_out:
            final_status = "timeout"
            header = f"Job #{job_id} timed out after {timeout_sec}s" if cfg.lang == "en" else f"Задача #{job_id} превысила таймаут {timeout_sec}с"
            body = "Execution timed out." if cfg.lang == "en" else "Превышен лимит времени выполнения."
        else:
            parsed = parse_agy_json_output(stdout_text) if backend in {"agy", "openai_local"} else None
            if parsed is not None:
                new_cid = str(parsed.get("conversation_id") or conv_id)
                resp_text = str(parsed.get("response") or "").strip()
                err_text = str(parsed.get("error") or "").strip()
                st_flag = str(parsed.get("status") or ("SUCCESS" if rc == 0 else "ERROR"))
                ok_run = st_flag == "SUCCESS" and bool(resp_text)
            else:
                resp_text = stdout_text.strip()
                err_text = stderr_text.strip()
                ok_run = rc == 0 and bool(resp_text)
                if ok_run and not new_cid:
                    new_cid = f"custom-{job_id}"

            if ok_run:
                final_status = "done"
                header = f"Job #{job_id} · {ws_label} · {model_label} · {mode} · {elapsed}s"
                clean_body, files_to_send = extract_safe_send_files(cfg, resp_text, out_dir)
                body = clean_body or ("Completed (files attached)." if cfg.lang == "en" else "Готово, файлы отправлены.")
            else:
                final_status = "error"
                header = f"Job #{job_id} error ({ws_label} · {elapsed}s)" if cfg.lang == "en" else f"Задача #{job_id} ошибка ({ws_label} · {elapsed}с)"
                detail = err_text or resp_text or f"exit code {rc}"
                body = bridge.mask_token(detail[-1200:], cfg.bot_token)

        if voice_transcript:
            vt_prefix = f"Transcript: \"{voice_transcript[:200]}\"\n\n" if cfg.lang == "en" else f"Распознано: «{voice_transcript[:200]}»\n\n"
            body = vt_prefix + body

        (job_dir / "response.md").write_text(body + "\n", encoding="utf-8")

        sent_paths: list[str] = []
        for fpath in files_to_send:
            if deliver_file_attachment(cfg, fpath, thread_id=thread_id):
                sent_paths.append(str(fpath))

        final_updates: dict[str, Any] = {
            "status": final_status,
            "finished_at": bridge.utc_now_str(),
            "finished_ts": finished_ts,
            "duration_sec": elapsed,
            "conversation_id": new_cid if final_status == "done" else conv_id,
            "exit_code": rc,
            "sent_files": sent_paths,
            "child_pgid": None,
            "pid": None,
        }
        if final_status == "error":
            final_updates["error"] = body

        _safe_update_state_before_terminal(
            cfg,
            scope_key,
            job_id,
            new_cid if final_status == "done" else "",
            finished_ts,
            job_backend=backend,
            final_status=final_status,
            prev_active_job_id=prev_active_id,
            prev_active_updated_ts=prev_active_ts,
            prev_last_job_id=prev_last_id,
        )
        _sync_job_fields(job_dir, job, final_updates)

        full_message = f"{header}\n\n{body}"
        deliver_text_response(cfg, full_message, thread_id=thread_id, out_dir=out_dir, job_id=job_id)
        return 0 if final_status == "done" else 1
    except Exception as exc:
        safe_err = bridge.mask_token(str(exc), cfg.bot_token)
        err_text = (
            f"Задача #{job_id} завершилась ошибкой: {safe_err}"
            if cfg.lang == "ru"
            else f"Job #{job_id} failed: {safe_err}"
        )
        exc_ts = time.time()
        try:
            (job_dir / "response.md").write_text(err_text + "\n", encoding="utf-8")
        except OSError as resp_err:
            print(
                f"[telegram-agent-bridge] response write error for job #{job_id}: "
                f"{bridge.mask_token(str(resp_err), cfg.bot_token)}",
                file=sys.stderr,
            )
        _safe_update_state_before_terminal(
            cfg,
            scope_key,
            job_id,
            "",
            exc_ts,
            job_backend=backend,
            final_status="error",
            prev_active_job_id=prev_active_id,
            prev_active_updated_ts=prev_active_ts,
            prev_last_job_id=prev_last_id,
        )
        if isinstance(job, dict) and job:
            _sync_job_fields(
                job_dir,
                job,
                {
                    "status": "error",
                    "error": safe_err,
                    "finished_at": bridge.utc_now_str(),
                    "finished_ts": exc_ts,
                    "child_pgid": None,
                    "pid": None,
                },
            )
        deliver_text_response(cfg, err_text, thread_id=thread_id, out_dir=out_dir, job_id=job_id)
        return bridge.EX_CONFIG if isinstance(exc, bridge.ConfigError) else 1
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fp.close()


if __name__ == "__main__":
    raise SystemExit(main())
