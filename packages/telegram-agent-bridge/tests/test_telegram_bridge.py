from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PKG_DIR = Path(__file__).resolve().parents[1]
PACKAGES_PARENT = PKG_DIR.parent
POLLER_PATH = PKG_DIR / "poller.py"
RUNNER_PATH = PKG_DIR / "runner.py"

SYNTH_OWNER_ID = "123456789"
SYNTH_BOT_TOKEN = "123456:TEST_TOKEN_SYNTHETIC"


def import_tg_pkg():
    if str(PACKAGES_PARENT) not in sys.path:
        sys.path.insert(0, str(PACKAGES_PARENT))
    pkg_name = "telegram_agent_bridge"
    # Map hyphenated folder `telegram-agent-bridge` as importable package `telegram_agent_bridge`
    init_py = PKG_DIR / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        init_py,
        submodule_search_locations=[str(PKG_DIR)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load package from {init_py}")
    pkg = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = pkg
    spec.loader.exec_module(pkg)

    modules = {}
    for sub in ("bridge", "poller", "runner", "stt", "hermes_plugin"):
        sub_spec = importlib.util.spec_from_file_location(f"{pkg_name}.{sub}", PKG_DIR / f"{sub}.py")
        if sub_spec is None or sub_spec.loader is None:
            raise ImportError(f"Missing {sub}.py")
        mod = importlib.util.module_from_spec(sub_spec)
        sys.modules[f"{pkg_name}.{sub}"] = mod
        sub_spec.loader.exec_module(mod)
        modules[sub] = mod
    return modules


class MockTelegramServer:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.updates_queue: list[tuple[int, dict[str, Any]]] = []
        self.file_info: dict[str, dict[str, Any]] = {}
        self.file_blobs: dict[str, bytes] = {}
        self.send_message_statuses: list[int] = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _read_body(self) -> bytes:
                cl = int(self.headers.get("Content-Length", "0"))
                return self.rfile.read(cl) if cl > 0 else b""

            def _reply_json(self, status: int, obj: dict[str, Any], extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                outer.calls.append({"method": "GET", "path": self.path, "body": b""})
                if "/file/bot" in self.path:
                    file_rel = self.path.split("/file/bot", 1)[1].split("/", 1)[1]
                    blob = outer.file_blobs.get(file_rel, b"hello")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(blob)))
                    self.end_headers()
                    try:
                        self.wfile.write(blob)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    return
                if "/getUpdates" in self.path:
                    if outer.updates_queue:
                        st, payload = outer.updates_queue.pop(0)
                        hdrs = {}
                        if st == 429:
                            ra = str((payload.get("parameters") or {}).get("retry_after", 2))
                            hdrs["Retry-After"] = ra
                        self._reply_json(st, payload, hdrs)
                    else:
                        self._reply_json(200, {"ok": True, "result": []})
                    return
                self._reply_json(404, {"ok": False, "description": "not found"})

            def do_POST(self) -> None:
                body = self._read_body()
                ctype = self.headers.get("Content-Type", "")
                parsed: Any = None
                if "application/json" in ctype and body:
                    try:
                        parsed = json.loads(body.decode("utf-8"))
                    except ValueError:
                        parsed = None
                outer.calls.append({"method": "POST", "path": self.path, "content_type": ctype, "body": body, "json": parsed})

                if self.path.endswith("/getUpdates"):
                    if outer.updates_queue:
                        st, payload = outer.updates_queue.pop(0)
                        hdrs = {}
                        if st == 429:
                            ra = str((payload.get("parameters") or {}).get("retry_after", 2))
                            hdrs["Retry-After"] = ra
                        self._reply_json(st, payload, hdrs)
                    else:
                        self._reply_json(200, {"ok": True, "result": []})
                    return

                if self.path.endswith("/getFile"):
                    fid = (parsed or {}).get("file_id", "")
                    info = outer.file_info.get(fid, {"file_id": fid, "file_size": 5, "file_path": "docs/a.txt"})
                    self._reply_json(200, {"ok": True, "result": info})
                    return

                if self.path.endswith("/sendMessage"):
                    if outer.send_message_statuses:
                        st = outer.send_message_statuses.pop(0)
                        if st != 200:
                            self._reply_json(st, {"ok": False, "error_code": st, "description": "simulated error"})
                            return
                    self._reply_json(200, {"ok": True, "result": {"message_id": len(outer.calls)}})
                    return

                if self.path.endswith("/sendDocument") or self.path.endswith("/sendPhoto"):
                    self._reply_json(200, {"ok": True, "result": {"message_id": len(outer.calls)}})
                    return

                self._reply_json(200, {"ok": True, "result": {}})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.api_base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class MockOpenAiServer:
    def __init__(self, delay_sec: float = 0.0, reply_text: str = "Local Qwen answer OK") -> None:
        self.delay_sec = delay_sec
        self.reply_text = reply_text
        self.requests: list[dict[str, Any]] = []
        self.auth_headers: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(cl) if cl > 0 else b"{}"
                outer.auth_headers.append(self.headers.get("Authorization", ""))
                outer.requests.append(json.loads(body.decode("utf-8")))
                if outer.delay_sec > 0:
                    time.sleep(outer.delay_sec)
                payload = json.dumps(
                    {
                        "id": "chatcmpl-local-1",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": outer.reply_text}}],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class TelegramAgentBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="lak-tg-suite-")
        self.root = Path(self.tmp.name)
        self.home_dir = self.root / "fakehome"
        self.state_dir = self.root / "state"
        self.ws_a = self.root / "workspaces" / "proj-alpha"
        self.ws_b = self.root / "workspaces" / "proj-beta"
        for d in (self.home_dir, self.state_dir, self.ws_a, self.ws_b):
            d.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home_dir),
            "XDG_CONFIG_HOME": str(self.home_dir / ".config"),
            "XDG_STATE_HOME": str(self.home_dir / ".local" / "state"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "OWNER_TELEGRAM_ID": SYNTH_OWNER_ID,
            "TELEGRAM_BOT_TOKEN": SYNTH_BOT_TOKEN,
            "TELEGRAM_BRIDGE_STATE_DIR": str(self.state_dir),
            "ALLOWED_WORKSPACES": f"alpha={self.ws_a}:beta={self.ws_b}",
            "BOT_LANG": "en",
            "TELEGRAM_BRIDGE_STOP_GRACE_SEC": "0.25",
        }
        if extra:
            env.update(extra)
        return env

    def test_01_fail_closed_startup_validation_exits_78_and_masks_token(self) -> None:
        bad_cases = [
            {"OWNER_TELEGRAM_ID": ""},
            {"OWNER_TELEGRAM_ID": "012345"},
            {"OWNER_TELEGRAM_ID": "not-digits"},
            {"TELEGRAM_BOT_TOKEN": ""},
            {"ALLOWED_WORKSPACES": ""},
            {"ALLOWED_WORKSPACES": f"missing={self.root / 'does-not-exist'}"},
        ]
        for override in bad_cases:
            env = self._base_env(override)
            res = subprocess.run(
                [sys.executable, "-B", str(POLLER_PATH), "--once"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 78, f"Expected exit 78 for {override}, got {res.returncode}: {res.stderr}")
            self.assertNotIn("TEST_TOKEN_SYNTHETIC", res.stderr)
            self.assertNotIn("TEST_TOKEN_SYNTHETIC", res.stdout)

        mods = import_tg_pkg()
        masked = mods["bridge"].mask_token(f"Error calling https://api.telegram.org/bot{SYNTH_BOT_TOKEN}/getUpdates", SYNTH_BOT_TOKEN)
        self.assertIn("123456:[REDACTED]", masked)
        self.assertNotIn("TEST_TOKEN_SYNTHETIC", masked)

    def test_02_forbidden_root_workspaces_home_tmp_slash_exit_78(self) -> None:
        for forbidden in ["/", str(self.home_dir), "/tmp"]:
            env = self._base_env({"ALLOWED_WORKSPACES": f"root={forbidden}"})
            res = subprocess.run(
                [sys.executable, "-B", str(POLLER_PATH), "--once"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            self.assertEqual(res.returncode, 78, f"Expected exit 78 for ALLOWED_WORKSPACES={forbidden}")

    def test_03_poller_lock_blocks_second_instance_with_exit_1_before_get_updates(self) -> None:
        tg = MockTelegramServer()
        try:
            lock_path = self.state_dir / "poller.lock"
            with open(lock_path, "w", encoding="utf-8") as lock_fp:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                env = self._base_env({"TELEGRAM_API_BASE": tg.api_base})
                res = subprocess.run(
                    [sys.executable, "-B", str(POLLER_PATH), "--once"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn("poller.lock", res.stderr)
                self.assertEqual(len(tg.calls), 0, "Second poller must NOT invoke getUpdates before acquiring poller.lock")
        finally:
            tg.close()

    def test_04_poller_ignores_unauthorized_users_bots_groups_and_edited_message(self) -> None:
        tg = MockTelegramServer()
        tg.updates_queue.append(
            (
                200,
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "message": {
                                "message_id": 1,
                                "chat": {"id": 99999999, "type": "private"},
                                "from": {"id": 99999999, "is_bot": False},
                                "text": "/status",
                            },
                        },
                        {
                            "update_id": 11,
                            "message": {
                                "message_id": 2,
                                "chat": {"id": int(SYNTH_OWNER_ID), "type": "private"},
                                "from": {"id": int(SYNTH_OWNER_ID), "is_bot": True},
                                "text": "/status",
                            },
                        },
                        {
                            "update_id": 12,
                            "message": {
                                "message_id": 3,
                                "chat": {"id": -100555, "type": "supergroup"},
                                "from": {"id": int(SYNTH_OWNER_ID), "is_bot": False},
                                "text": "/status",
                            },
                        },
                        {
                            "update_id": 13,
                            "edited_message": {
                                "message_id": 4,
                                "chat": {"id": int(SYNTH_OWNER_ID), "type": "private"},
                                "from": {"id": int(SYNTH_OWNER_ID), "is_bot": False},
                                "text": "do something",
                            },
                        },
                    ],
                },
            )
        )
        try:
            env = self._base_env({"TELEGRAM_API_BASE": tg.api_base})
            res = subprocess.run([sys.executable, "-B", str(POLLER_PATH), "--once"], env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(res.returncode, 0, res.stderr)
            send_calls = [c for c in tg.calls if c["path"].endswith("/sendMessage")]
            self.assertEqual(len(send_calls), 0)
            st = json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(st.get("last_update_id"), 13)
        finally:
            tg.close()

    def test_05_poller_persists_last_update_id_before_job_spawn_and_sets_socket_timeout(self) -> None:
        mods = import_tg_pkg()
        poller = mods["poller"]
        observed_state_on_dispatch: list[int | None] = []
        observed_timeouts: list[float] = []

        cfg = mods["bridge"].load_bridge_config(self._base_env({"TELEGRAM_POLL_TIMEOUT_SEC": "20"}))
        self.assertEqual(poller.compute_poll_socket_timeout(20), 35.0)

        def fake_api_call(_cfg: Any, method: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            observed_timeouts.append(timeout)
            if method == "getUpdates":
                return {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 77,
                            "message": {
                                "message_id": 1,
                                "chat": {"id": int(SYNTH_OWNER_ID), "type": "private"},
                                "from": {"id": int(SYNTH_OWNER_ID), "is_bot": False},
                                "text": "/status",
                            },
                        }
                    ],
                }
            return {"ok": True, "result": {}}

        def spy_dispatch(_cfg: Any, _msg: dict[str, Any]) -> str:
            st = json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))
            observed_state_on_dispatch.append(st.get("last_update_id"))
            return "status ok"

        poller.poll_once(cfg, api_caller=fake_api_call, message_dispatcher=spy_dispatch)
        self.assertEqual(observed_state_on_dispatch, [77])
        self.assertEqual(observed_timeouts[0], 35.0)

    def test_06_poller_handles_429_retry_after_and_masks_network_errors(self) -> None:
        mods = import_tg_pkg()
        poller = mods["poller"]
        tg = MockTelegramServer()
        tg.updates_queue.append(
            (429, {"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 4}})
        )
        slept: list[float] = []
        try:
            cfg = mods["bridge"].load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}))
            poller.poll_once(cfg, sleep_fn=lambda s: slept.append(s))
            self.assertEqual(slept, [4.0])
        finally:
            tg.close()

    def test_07_poller_exits_78_on_http_409_conflict(self) -> None:
        tg = MockTelegramServer()
        tg.updates_queue.append((409, {"ok": False, "error_code": 409, "description": "Conflict: terminated by other getUpdates"}))
        try:
            env = self._base_env({"TELEGRAM_API_BASE": tg.api_base})
            res = subprocess.run([sys.executable, "-B", str(POLLER_PATH), "--once"], env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(res.returncode, 78)
            self.assertNotIn("TEST_TOKEN_SYNTHETIC", res.stderr)
            self.assertIn("409", res.stderr)
        finally:
            tg.close()

    def test_08_poller_enforces_20mb_getfile_and_streaming_download_limit(self) -> None:
        mods = import_tg_pkg()
        poller = mods["poller"]
        tg = MockTelegramServer()
        limit = 20 * 1024 * 1024
        tg.file_info["declared_huge"] = {"file_id": "declared_huge", "file_size": limit + 100, "file_path": "docs/huge1.bin"}
        tg.file_info["lying_huge"] = {"file_id": "lying_huge", "file_size": 100, "file_path": "docs/huge2.bin"}
        tg.file_blobs["docs/huge2.bin"] = b"Z" * (limit + 64)
        try:
            cfg = mods["bridge"].load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}))
            with self.assertRaises(poller.MediaTooLargeError):
                poller.download_telegram_media(cfg, "declared_huge", ".bin")
            with self.assertRaises(poller.MediaTooLargeError):
                poller.download_telegram_media(cfg, "lying_huge", ".bin")
            inbox_files = list((self.state_dir / "inbox").glob("*")) if (self.state_dir / "inbox").exists() else []
            self.assertEqual(inbox_files, [])
        finally:
            tg.close()

    def test_09_state_lock_prevents_duplicate_job_ids_under_concurrency(self) -> None:
        worker_code = (
            "import os, sys\n"
            f"sys.path.insert(0, {str(PACKAGES_PARENT)!r})\n"
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('telegram_agent_bridge', {str(PKG_DIR / '__init__.py')!r}, submodule_search_locations=[{str(PKG_DIR)!r}])\n"
            "pkg = importlib.util.module_from_spec(spec); sys.modules['telegram_agent_bridge'] = pkg; spec.loader.exec_module(pkg)\n"
            f"bspec = importlib.util.spec_from_file_location('telegram_agent_bridge.bridge', {str(PKG_DIR / 'bridge.py')!r})\n"
            "bmod = importlib.util.module_from_spec(bspec); sys.modules['telegram_agent_bridge.bridge'] = bmod; bspec.loader.exec_module(bmod)\n"
            "cfg = bmod.load_bridge_config(os.environ)\n"
            "ids = [bmod.allocate_job_slot(cfg) for _ in range(5)]\n"
            "print(','.join(ids))\n"
        )
        env = self._base_env()
        procs = [subprocess.Popen([sys.executable, "-B", "-c", worker_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
        allocated: list[str] = []
        for p in procs:
            out, err = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 0, err)
            allocated.extend([x for x in out.strip().split(",") if x])
        self.assertEqual(len(allocated), 20)
        self.assertEqual(len(set(allocated)), 20)

    def test_10_default_plan_mode_blocks_work_command_mode_switch_and_work_resume(self) -> None:
        mods = import_tg_pkg()
        bridge = mods["bridge"]
        cfg = bridge.load_bridge_config(self._base_env({"TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true"}))

        self.assertEqual(cfg.default_mode, "plan")
        self.assertFalse(cfg.allow_write)

        # /mode work blocked
        r_mode = bridge.handle_owner_text(cfg, "/mode work")
        self.assertIn("AGENT_ALLOW_WRITE=1", r_mode)

        # /work <task> blocked
        r_work_cmd = bridge.handle_owner_text(cfg, "/work modify file")
        self.assertIn("AGENT_ALLOW_WRITE=1", r_work_cmd)

        # inline 'work <task>' prefix blocked
        r_work_inline = bridge.handle_owner_text(cfg, "work edit index.ts")
        self.assertIn("AGENT_ALLOW_WRITE=1", r_work_inline)

        # Seed a past work job #1 with conversation_id and verify resume is blocked when AGENT_ALLOW_WRITE != 1
        jdir = self.state_dir / "jobs" / "1"
        (jdir / "out").mkdir(parents=True, exist_ok=True)
        (jdir / "job.json").write_text(
            json.dumps(
                {
                    "id": "1",
                    "status": "done",
                    "mode": "work",
                    "workspace": "alpha",
                    "cwd": str(self.ws_a),
                    "conversation_id": "conv-prev-work-1",
                    "finished_ts": time.time(),
                }
            ),
            encoding="utf-8",
        )
        r_resume = bridge.handle_owner_text(cfg, "/r 1 continue editing")
        self.assertIn("AGENT_ALLOW_WRITE=1", r_resume)
        self.assertFalse((self.state_dir / "jobs" / "2" / "job.json").exists())

    def test_11_runner_second_line_of_defense_blocks_work_job_without_allow_write(self) -> None:
        tg = MockTelegramServer()
        try:
            marker = self.root / "should-not-run.txt"
            fake_agy = self.root / "fake_agy.py"
            fake_agy.write_text(
                f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            jdir = self.state_dir / "jobs" / "1"
            (jdir / "out").mkdir(parents=True, exist_ok=True)
            (jdir / "job.json").write_text(
                json.dumps(
                    {
                        "id": "1",
                        "status": "starting",
                        "backend": "agy",
                        "mode": "work",
                        "workspace": "alpha",
                        "cwd": str(self.ws_a),
                        "model_id": "gemini-4-neon-high",
                        "prompt": "try write",
                    }
                ),
                encoding="utf-8",
            )

            env = self._base_env({"TELEGRAM_API_BASE": tg.api_base, "AGY_BIN": str(fake_agy)})
            env.pop("AGENT_ALLOW_WRITE", None)
            res = subprocess.run([sys.executable, "-B", str(RUNNER_PATH), "1"], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 78)
            self.assertFalse(marker.exists(), "Agent binary must NOT execute in work mode without AGENT_ALLOW_WRITE=1")
            saved = json.loads((jdir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "error")
        finally:
            tg.close()

    def test_12_agy_plan_mode_uses_plan_flag_without_command_or_write_file(self) -> None:
        mods = import_tg_pkg()
        runner = mods["runner"]
        cfg = mods["bridge"].load_bridge_config(self._base_env({"AGY_BIN": "/usr/bin/agy"}))
        out_dir = self.state_dir / "jobs" / "1" / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd, settings_obj = runner.build_agy_command(
            cfg=cfg,
            mode="plan",
            model_id="gemini-4-neon-high",
            cwd=self.ws_a,
            out_dir=out_dir,
            conv_id="",
            full_prompt="Analyze architecture",
        )
        self.assertEqual(cmd[1:3], ["--mode", "plan"])
        allow = settings_obj["permissions"]["allow"]
        deny = settings_obj["permissions"]["deny"]
        self.assertFalse(any("command(" in rule for rule in allow), f"command(*) forbidden in plan mode: {allow}")
        self.assertFalse(any("write_file(" in rule for rule in allow), f"write_file forbidden in plan mode: {allow}")
        self.assertTrue(all(rule.startswith("read_file(") for rule in allow))
        self.assertIn("command(*)", deny)
        self.assertIn("write_file(*)", deny)

    def test_13_agy_work_mode_when_explicitly_enabled_scopes_write_file_to_cwd_and_out(self) -> None:
        mods = import_tg_pkg()
        runner = mods["runner"]
        cfg = mods["bridge"].load_bridge_config(self._base_env({"AGENT_ALLOW_WRITE": "1", "AGY_BIN": "/usr/bin/agy"}))
        out_dir = self.state_dir / "jobs" / "2" / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd, settings_obj = runner.build_agy_command(
            cfg=cfg,
            mode="work",
            model_id="gemini-4-neon-high",
            cwd=self.ws_a,
            out_dir=out_dir,
            conv_id="conv-1",
            full_prompt="Implement fix",
        )
        self.assertEqual(cmd[1:3], ["--mode", "auto"])
        allow = settings_obj["permissions"]["allow"]
        write_rules = [r for r in allow if r.startswith("write_file(")]
        self.assertEqual(
            set(write_rules),
            {f"write_file({self.ws_a.resolve()})", f"write_file({out_dir.resolve()})"},
        )

    def test_14_openai_local_runs_asynchronously_in_runner_without_blocking_poller(self) -> None:
        tg = MockTelegramServer()
        llm = MockOpenAiServer(delay_sec=0.35, reply_text="Async Qwen response complete")
        try:
            mods = import_tg_pkg()
            bridge = mods["bridge"]
            env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "OPENAI_LOCAL_BASE_URL": llm.base_url,
                    "OPENAI_LOCAL_MODEL": "qwen3-coder-local",
                }
            )
            cfg = bridge.load_bridge_config(env)
            t0 = time.monotonic()
            ack = bridge.handle_owner_text(cfg, "/q explain event loop", spawn_env=env)
            dispatch_elapsed = time.monotonic() - t0
            self.assertLess(dispatch_elapsed, 0.25, "/q must spawn runner asynchronously without waiting for LLM")
            self.assertIn("#1", ack)

            deadline = time.monotonic() + 5.0
            done = False
            while time.monotonic() < deadline:
                j = json.loads((self.state_dir / "jobs" / "1" / "job.json").read_text(encoding="utf-8"))
                if j.get("status") == "done":
                    done = True
                    break
                time.sleep(0.05)
            self.assertTrue(done, "Async openai_local runner did not finish")
            self.assertEqual(len(llm.requests), 1)
            self.assertEqual(llm.requests[0]["model"], "qwen3-coder-local")
        finally:
            llm.close()
            tg.close()

    def test_15_custom_argv_backend_executes_plan_and_work_argv_without_shell(self) -> None:
        tg = MockTelegramServer()
        try:
            custom_tool = self.root / "custom_cli.py"
            custom_tool.write_text(
                "#!/usr/bin/env python3\nimport sys\nprint('CUSTOM_OK:' + sys.argv[1] + ':' + sys.argv[2])\n",
                encoding="utf-8",
            )
            custom_tool.chmod(0o755)

            jdir = self.state_dir / "jobs" / "1"
            (jdir / "out").mkdir(parents=True, exist_ok=True)
            (jdir / "job.json").write_text(
                json.dumps(
                    {
                        "id": "1",
                        "status": "starting",
                        "backend": "custom_argv",
                        "mode": "plan",
                        "workspace": "alpha",
                        "cwd": str(self.ws_a),
                        "model_id": "custom-m",
                        "prompt": "hello; echo INJECTED",
                    }
                ),
                encoding="utf-8",
            )
            plan_argv = json.dumps([str(custom_tool), "PLAN_MODE", "{prompt}"])
            env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_BACKEND": "custom_argv",
                    "AGENT_CUSTOM_PLAN_ARGV_JSON": plan_argv,
                }
            )
            res = subprocess.run([sys.executable, "-B", str(RUNNER_PATH), "1"], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)
            resp_md = (jdir / "response.md").read_text(encoding="utf-8")
            self.assertIn("CUSTOM_OK:PLAN_MODE:hello; echo INJECTED", resp_md)
        finally:
            tg.close()

    def test_16_cancel_flag_before_runner_start_aborts_immediately(self) -> None:
        tg = MockTelegramServer()
        try:
            marker = self.root / "never_started.txt"
            fake_agy = self.root / "fake_agy_cancel.py"
            fake_agy.write_text(
                f"#!/usr/bin/env python3\nfrom pathlib import Path\nPath({str(marker)!r}).write_text('started')\n",
                encoding="utf-8",
            )
            fake_agy.chmod(0o755)

            jdir = self.state_dir / "jobs" / "1"
            (jdir / "out").mkdir(parents=True, exist_ok=True)
            (jdir / "cancel.flag").write_text("cancelled", encoding="utf-8")
            (jdir / "job.json").write_text(
                json.dumps(
                    {
                        "id": "1",
                        "status": "starting",
                        "backend": "agy",
                        "mode": "plan",
                        "workspace": "alpha",
                        "cwd": str(self.ws_a),
                        "model_id": "m",
                        "prompt": "do work",
                    }
                ),
                encoding="utf-8",
            )
            env = self._base_env({"TELEGRAM_API_BASE": tg.api_base, "AGY_BIN": str(fake_agy)})
            res = subprocess.run([sys.executable, "-B", str(RUNNER_PATH), "1"], env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(marker.exists())
            saved = json.loads((jdir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "stopped")
        finally:
            tg.close()

    def test_17_stop_escalates_sigterm_to_sigkill_across_process_group_and_stt(self) -> None:
        tg = MockTelegramServer()
        try:
            grandchild_pid_file = self.root / "grandchild.pid"
            stubborn_agent = self.root / "stubborn_agent.py"
            stubborn_agent.write_text(
                "#!/usr/bin/env python3\n"
                "import os, signal, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
                f"Path({str(grandchild_pid_file)!r}).write_text(str(gc.pid))\n"
                "time.sleep(60)\n",
                encoding="utf-8",
            )
            stubborn_agent.chmod(0o755)

            mods = import_tg_pkg()
            bridge = mods["bridge"]
            env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGY_BIN": str(stubborn_agent),
                    "TELEGRAM_BRIDGE_STOP_GRACE_SEC": "0.25",
                }
            )
            cfg = bridge.load_bridge_config(env)
            ack = bridge.handle_owner_text(cfg, "run stubborn analysis", spawn_env=env)
            self.assertIn("#1", ack)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not grandchild_pid_file.exists():
                time.sleep(0.05)
            self.assertTrue(grandchild_pid_file.exists(), "Stubborn agent grandchild did not start")
            gc_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())

            stop_reply = bridge.handle_owner_text(cfg, "/stop 1", spawn_env=env)
            self.assertIn("#1", stop_reply)

            # Wait briefly for SIGKILL escalation and process reap
            end_wait = time.monotonic() + 3.0
            gc_alive = True
            while time.monotonic() < end_wait:
                try:
                    os.kill(gc_pid, 0)
                except OSError:
                    gc_alive = False
                    break
                time.sleep(0.05)
            self.assertFalse(gc_alive, f"Grandchild process {gc_pid} survived SIGTERM->SIGKILL process group escalation")
        finally:
            tg.close()

    def test_18_sandbox_blocks_outside_workspaces_symlinks_and_all_secret_patterns(self) -> None:
        mods = import_tg_pkg()
        bridge = mods["bridge"]
        cfg = bridge.load_bridge_config(self._base_env())
        out_dir = self.state_dir / "jobs" / "9" / "out"
        out_dir.mkdir(parents=True, exist_ok=True)

        # Allowed files inside ALLOWED_WORKSPACES and job_dir/out
        ok_ws = self.ws_a / "docs" / "architecture.pdf"
        ok_ws.parent.mkdir(parents=True, exist_ok=True)
        ok_ws.write_bytes(b"%PDF-1.4 ok")
        ok_out = out_dir / "chart.png"
        ok_out.write_bytes(b"\x89PNG\r\n\x1a\nok")

        self.assertTrue(bridge.is_safe_send_path(ok_ws, cfg.workspaces, out_dir))
        self.assertTrue(bridge.is_safe_send_path(ok_out, cfg.workspaces, out_dir))

        # Forbidden outside ALLOWED_WORKSPACES (in $HOME and /tmp)
        home_npmrc = self.home_dir / ".npmrc"
        home_npmrc.write_text("//registry.npmjs.org/:_authToken=test", encoding="utf-8")
        gh_hosts = self.home_dir / ".config" / "gh" / "hosts.yml"
        gh_hosts.parent.mkdir(parents=True, exist_ok=True)
        gh_hosts.write_text("github.com:\n", encoding="utf-8")
        outside_home_doc = self.home_dir / "notes.pdf"
        outside_home_doc.write_bytes(b"%PDF-1.4 outside")
        outside_root_tmp = self.root / "outside-temp.txt"
        outside_root_tmp.write_text("outside", encoding="utf-8")

        for outside in (home_npmrc, gh_hosts, outside_home_doc, outside_root_tmp):
            self.assertFalse(bridge.is_safe_send_path(outside, cfg.workspaces, out_dir), f"Must block outside path: {outside}")

        # Symlink inside workspace escaping outside workspace -> blocked!
        esc_link = self.ws_a / "escape.pdf"
        esc_link.symlink_to(outside_home_doc)
        self.assertFalse(bridge.is_safe_send_path(esc_link, cfg.workspaces, out_dir))

        # Secret blacklist patterns INSIDE workspace -> all strictly blocked!
        secret_rel_paths = [
            ".env",
            ".env.production",
            ".envrc",
            ".env~",
            ".env-local",
            ".env_prod",
            "service.env",
            ".ssh/id_ed25519",
            ".aws/config",
            ".gnupg/trustdb.gpg",
            ".kube/config",
            ".docker/config.json",
            ".config/gh/hosts.yml",
            ".npmrc",
            ".pypirc",
            ".netrc",
            ".git-credentials",
            ".pgpass",
            "tls/server.pem",
            "tls/private.key",
            "tls/bundle.p12",
            "tls/cert.pfx",
            "passwords.kdbx",
            "data/config.sqlite",
            "notes/client_secret_list.md",
            "notes/oauth_token_cache.json",
            "notes/service_credential_dump.txt",
        ]
        for rel in secret_rel_paths:
            f = self.ws_a / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("sensitive", encoding="utf-8")
            self.assertFalse(bridge.is_safe_send_path(f, cfg.workspaces, out_dir), f"Must block secret path: {rel}")

        # Symlink with innocent name pointing to secret file inside workspace -> blocked via realpath!
        innocent_link = self.ws_a / "readme-copy.txt"
        innocent_link.symlink_to(self.ws_a / ".env")
        self.assertFalse(bridge.is_safe_send_path(innocent_link, cfg.workspaces, out_dir))

        # /get search and SEND_FILE: must NOT expose outside paths or .env* variants (.envrc, .env~, .env-local)
        runner = mods["runner"]
        self.assertIn("read_file(**/.env*)", runner.SECRET_DENY_RULES)
        self.assertIn("read_file(**/.ssh/**)", runner.SECRET_DENY_RULES)
        self.assertIn("read_file(**/auth.json)", runner.SECRET_DENY_RULES)
        self.assertIn("read_file(**/.credentials.json)", runner.SECRET_DENY_RULES)
        clean_out_dir = self.state_dir / "jobs" / "10" / "out"
        clean_out_dir.mkdir(parents=True, exist_ok=True)
        (clean_out_dir / ".envrc").write_text("export TOKEN=secret\n", encoding="utf-8")
        _clean, send_extracted = runner.extract_safe_send_files(
            cfg,
            f"Done\nSEND_FILE: {self.ws_a / '.envrc'}\nSEND_FILE: {self.ws_a / '.env~'}\nSEND_FILE: {self.ws_a / '.env-local'}\n",
            clean_out_dir,
        )
        self.assertEqual(send_extracted, [])

        tg = MockTelegramServer()
        try:
            cfg_tg = bridge.load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}))
            self.assertIn("not found", bridge.handle_owner_text(cfg_tg, "/get notes.pdf").lower())
            self.assertIn("not found", bridge.handle_owner_text(cfg_tg, "/get .npmrc").lower())
            self.assertIn("not found", bridge.handle_owner_text(cfg_tg, "/get .envrc").lower())
            ok_get = bridge.handle_owner_text(cfg_tg, "/get architecture.pdf")
            self.assertIn("architecture.pdf", ok_get)
        finally:
            tg.close()

    def test_19_delivery_retries_3_times_falls_back_to_plain_text_on_400_and_chunks(self) -> None:
        mods = import_tg_pkg()
        runner = mods["runner"]
        tg = MockTelegramServer()
        try:
            cfg = mods["bridge"].load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}))
            # 1) 502 twice, then 200 on 3rd attempt
            tg.send_message_statuses = [502, 502, 200]
            ok_retry = runner.deliver_text_response(cfg, "Retry message", thread_id="", retry_delay_sec=0.01)
            self.assertTrue(ok_retry)

            # 2) HTTP 400 on Markdown parse_mode -> automatic plain-text fallback
            before_count = len([c for c in tg.calls if c["path"].endswith("/sendMessage")])
            tg.send_message_statuses = [400, 200]
            ok_fallback = runner.deliver_text_response(
                cfg,
                "Broken *markdown_without_closing",
                thread_id="",
                parse_mode="Markdown",
                retry_delay_sec=0.01,
            )
            self.assertTrue(ok_fallback)
            after_calls = [c for c in tg.calls if c["path"].endswith("/sendMessage")][before_count:]
            self.assertEqual(len(after_calls), 2)
            self.assertEqual(after_calls[0]["json"].get("parse_mode"), "Markdown")
            self.assertNotIn("parse_mode", after_calls[1]["json"])

            # 3) Long text splits cleanly into multiple chunks
            chunks = runner.split_text_chunks(("Paragraph line.\n\n" * 400), limit=1000)
            self.assertGreater(len(chunks), 4)
            self.assertTrue(all(len(c) <= 1000 for c in chunks))
        finally:
            tg.close()

    def test_20_delivery_sends_document_for_responses_or_files_over_10mb(self) -> None:
        mods = import_tg_pkg()
        runner = mods["runner"]
        tg = MockTelegramServer()
        try:
            cfg = mods["bridge"].load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}))
            out_dir = self.state_dir / "jobs" / "20" / "out"
            out_dir.mkdir(parents=True, exist_ok=True)

            big_text = "A" * (10 * 1024 * 1024 + 512)
            ok = runner.deliver_text_response(cfg, big_text, thread_id="", out_dir=out_dir, job_id="20", retry_delay_sec=0.01)
            self.assertTrue(ok)
            doc_calls = [c for c in tg.calls if c["path"].endswith("/sendDocument")]
            self.assertEqual(len(doc_calls), 1)
        finally:
            tg.close()

    def test_21_bilingual_bot_lang_en_and_ru_without_em_dash(self) -> None:
        mods = import_tg_pkg()
        bridge = mods["bridge"]
        cfg_en = bridge.load_bridge_config(self._base_env({"BOT_LANG": "en"}))
        help_en = bridge.handle_owner_text(cfg_en, "/help")
        self.assertIn("Workspace", help_en)
        self.assertFalse(any("\u0400" <= ch <= "\u04ff" for ch in help_en), "EN help must contain 0 Cyrillic")

        cfg_ru = bridge.load_bridge_config(self._base_env({"BOT_LANG": "ru"}))
        help_ru = bridge.handle_owner_text(cfg_ru, "/help")
        self.assertNotIn("\u2014", help_ru, "RU help must contain 0 U+2014 em-dashes")
        self.assertTrue(any("\u0400" <= ch <= "\u04ff" for ch in help_ru))

    def test_22_stt_missing_faster_whisper_returns_install_hint_without_crash(self) -> None:
        mods = import_tg_pkg()
        stt = mods["stt"]
        fake_audio = self.root / "voice.ogg"
        fake_audio.write_bytes(b"OggS-fake")
        text, err = stt.transcribe_audio_files([str(fake_audio)], lang="en", force_missing_for_test=True)
        self.assertEqual(text, "")
        self.assertIn('python3 -m pip install --user "faster-whisper>=1.0.0"', err)

    def test_23_threads_swipe_reply_and_auto_continue_preserve_conversation_routing(self) -> None:
        mods = import_tg_pkg()
        bridge = mods["bridge"]
        cfg = bridge.load_bridge_config(self._base_env({"TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true"}))

        # Start job #1 in thread 101
        r1 = bridge.handle_owner_text(cfg, "audit schema", thread_id="101", topic_name="beta")
        self.assertIn("#1", r1)
        j1_path = self.state_dir / "jobs" / "1" / "job.json"
        j1 = json.loads(j1_path.read_text(encoding="utf-8"))
        self.assertEqual(j1["workspace"], "beta")
        self.assertEqual(j1["thread_id"], "101")
        j1["status"] = "done"
        j1["conversation_id"] = "conv-beta-101"
        j1["finished_ts"] = time.time() - 8 * 3600
        j1_path.write_text(json.dumps(j1), encoding="utf-8")

        # Start job #2 in main chat
        r2 = bridge.handle_owner_text(cfg, "check alpha readme")
        self.assertIn("#2", r2)
        j2_path = self.state_dir / "jobs" / "2" / "job.json"
        j2 = json.loads(j2_path.read_text(encoding="utf-8"))
        self.assertEqual(j2["parent_id"], "")
        j2["status"] = "done"
        j2["conversation_id"] = "conv-alpha-main"
        j2["finished_ts"] = time.time()
        j2_path.write_text(json.dumps(j2), encoding="utf-8")

        # Follow-up in thread 101 continues #1 even 8h later
        r3 = bridge.handle_owner_text(cfg, "verify indexes", thread_id="101", topic_name="beta")
        self.assertIn("#3", r3)
        j3 = json.loads((self.state_dir / "jobs" / "3" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j3["parent_id"], "1")
        self.assertEqual(j3["conversation_id"], "conv-beta-101")

        # Swipe Reply to #1 from main chat resumes #1 (since #1 was plan mode!)
        r4 = bridge.handle_owner_text(cfg, "summarize findings", reply_to_text="Job #1 completed")
        self.assertIn("#4", r4)
        j4 = json.loads((self.state_dir / "jobs" / "4" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j4["parent_id"], "1")
        self.assertEqual(j4["conversation_id"], "conv-beta-101")

    def test_24_hermes_plugin_registers_command_and_pre_dispatch_hook(self) -> None:
        mods = import_tg_pkg()
        hp = mods["hermes_plugin"]

        @dataclass
        class FakeCtx:
            commands: dict[str, Any] = field(default_factory=dict)
            hooks: dict[str, Any] = field(default_factory=dict)

            def register_command(self, name: str, handler: Any, **_kw: Any) -> None:
                self.commands[name] = handler

            def register_hook(self, name: str, handler: Any) -> None:
                self.hooks[name] = handler

        ctx = FakeCtx()
        hp.register(ctx)
        self.assertIn("agy", ctx.commands)
        self.assertIn("pre_gateway_dispatch", ctx.hooks)

        @dataclass
        class Src:
            platform: str = "telegram"
            chat_id: str = "99999"
            chat_type: str = "dm"
            user_id: str = "99999"

        @dataclass
        class Ev:
            text: str = "hello"
            source: Src = field(default_factory=Src)

        saved_env = {k: os.environ.get(k) for k in ("OWNER_TELEGRAM_ID", "ALLOWED_WORKSPACES", "TELEGRAM_BRIDGE_STATE_DIR", "TELEGRAM_BRIDGE_RUNNER_BIN")}
        try:
            os.environ["OWNER_TELEGRAM_ID"] = SYNTH_OWNER_ID
            os.environ["ALLOWED_WORKSPACES"] = f"alpha={self.ws_a}"
            os.environ["TELEGRAM_BRIDGE_STATE_DIR"] = str(self.state_dir)
            os.environ["TELEGRAM_BRIDGE_RUNNER_BIN"] = "/bin/true"

            # (b) Stranger plain message -> None
            self.assertIsNone(hp.on_pre_gateway_dispatch(Ev(text="hello")))

            # (a) Unauthorized /agy invocations (stranger user_id, group chat even with owner user_id, empty chat_type="")
            unauthorized_events = [
                Ev(text="/agy /jobs", source=Src(chat_id="99999", user_id="99999", chat_type="dm")),
                Ev(text="/agy@mybot /get README.md", source=Src(chat_id="99999", user_id="99999", chat_type="private")),
                Ev(text="/agy /jobs", source=Src(chat_id="-1001234", user_id=SYNTH_OWNER_ID, chat_type="group")),
                Ev(text="/agy@mybot /get README.md", source=Src(chat_id=SYNTH_OWNER_ID, user_id=SYNTH_OWNER_ID, chat_type="")),
            ]
            for bad_ev in unauthorized_events:
                res = hp.on_pre_gateway_dispatch(bad_ev)
                self.assertEqual(
                    res,
                    {"action": "skip", "reason": "unauthorized_agy_sender"},
                    f"Expected skip for unauthorized /agy event {bad_ev}",
                )

            # Misconfigured bridge must also skip /agy instead of falling through to unauthenticated handle_agy
            os.environ["OWNER_TELEGRAM_ID"] = ""
            self.assertEqual(
                hp.on_pre_gateway_dispatch(Ev(text="/agy /jobs", source=Src(chat_id=SYNTH_OWNER_ID, user_id=SYNTH_OWNER_ID, chat_type="dm"))),
                {"action": "skip", "reason": "bridge_misconfigured"},
            )
            self.assertIsNone(hp.on_pre_gateway_dispatch(Ev(text="hello")))
        finally:
            for k, val in saved_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    def test_25_hermes_plugin_blocks_direct_or_spoofed_handle_agy_and_allows_signed_owner_dm(self) -> None:
        import base64

        mods = import_tg_pkg()
        hp = mods["hermes_plugin"]

        @dataclass
        class Src:
            platform: str = "telegram"
            chat_id: str = SYNTH_OWNER_ID
            chat_type: str = "private"
            user_id: str = SYNTH_OWNER_ID

        @dataclass
        class Ev:
            text: str = ""
            source: Src = field(default_factory=Src)

        saved_env = {k: os.environ.get(k) for k in ("OWNER_TELEGRAM_ID", "ALLOWED_WORKSPACES", "TELEGRAM_BRIDGE_STATE_DIR", "TELEGRAM_BRIDGE_RUNNER_BIN")}
        try:
            os.environ["OWNER_TELEGRAM_ID"] = SYNTH_OWNER_ID
            os.environ["ALLOWED_WORKSPACES"] = f"alpha={self.ws_a}"
            os.environ["TELEGRAM_BRIDGE_STATE_DIR"] = str(self.state_dir)
            os.environ["TELEGRAM_BRIDGE_RUNNER_BIN"] = "/bin/true"

            # (c) Direct handle_agy without __ctx: or with spoofed base64 __ctx: -> returns "", 0 jobs created
            self.assertEqual(hp.handle_agy("/jobs"), "")
            self.assertEqual(hp.handle_agy("run unauthorized task"), "")

            forged_ctx = base64.urlsafe_b64encode(
                json.dumps({"thread_id": "", "topic": "", "auth": "forged-wrong-secret"}).encode("utf-8")
            ).decode("ascii").rstrip("=")
            self.assertEqual(hp.handle_agy(f"__ctx:{forged_ctx} run forged task"), "")
            jobs_dir = self.state_dir / "jobs"
            self.assertFalse(jobs_dir.exists() and any(jobs_dir.iterdir()), "Forged handle_agy must create 0 jobs")

            # (d) Legitimate owner DM -> on_pre_gateway_dispatch signs __ctx: and handle_agy executes cleanly
            owner_ev = Ev(text="inspect workspace architecture", source=Src(chat_type="private"))
            hook_out = hp.on_pre_gateway_dispatch(owner_ev)
            self.assertIsInstance(hook_out, dict)
            assert isinstance(hook_out, dict)
            self.assertEqual(hook_out.get("action"), "rewrite")
            rewritten = hook_out["text"]
            self.assertTrue(rewritten.startswith("/agy __ctx:"))
            tail_args = rewritten[len("/agy") :].strip()
            reply = hp.handle_agy(tail_args)
            self.assertIn("#1", reply)
            self.assertTrue((self.state_dir / "jobs" / "1" / "job.json").is_file())
        finally:
            for k, val in saved_env.items():
                if val is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = val

    def test_26_runner_handles_missing_agent_binary_and_poller_survives_download_failure(self) -> None:
        tg = MockTelegramServer()
        try:
            # (a) Missing AGY_BIN must NOT crash runner silently in status='running'; must record error and notify owner
            jdir = self.state_dir / "jobs" / "1"
            (jdir / "out").mkdir(parents=True, exist_ok=True)
            (jdir / "job.json").write_text(
                json.dumps(
                    {
                        "id": "1",
                        "status": "starting",
                        "backend": "agy",
                        "mode": "plan",
                        "workspace": "alpha",
                        "cwd": str(self.ws_a),
                        "model_id": "gemini-4-neon-high",
                        "prompt": "analyze repo",
                    }
                ),
                encoding="utf-8",
            )
            env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGY_BIN": str(self.root / "nonexistent-agy-binary"),
                }
            )
            res = subprocess.run(
                [sys.executable, "-B", str(RUNNER_PATH), "1"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 1)
            saved_job = json.loads((jdir / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_job["status"], "error")
            self.assertTrue(bool(saved_job.get("error")), "job['error'] must be populated on binary spawn failure")
            self.assertIsNone(saved_job.get("pid"))
            self.assertTrue((jdir / "response.md").is_file())
            sent_msgs = [c for c in tg.calls if c["path"].endswith("/sendMessage")]
            self.assertGreaterEqual(len(sent_msgs), 1, "Owner must receive Telegram error notification when AGY_BIN is missing")

            # Also verify ConfigError inside runner (e.g., custom_argv work mode missing AGENT_CUSTOM_WORK_ARGV_JSON)
            jdir2 = self.state_dir / "jobs" / "2"
            (jdir2 / "out").mkdir(parents=True, exist_ok=True)
            (jdir2 / "job.json").write_text(
                json.dumps(
                    {
                        "id": "2",
                        "status": "starting",
                        "backend": "custom_argv",
                        "mode": "work",
                        "workspace": "alpha",
                        "cwd": str(self.ws_a),
                        "model_id": "custom",
                        "prompt": "edit",
                    }
                ),
                encoding="utf-8",
            )
            env2 = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_ALLOW_WRITE": "1",
                    "AGENT_BACKEND": "custom_argv",
                    "AGENT_CUSTOM_PLAN_ARGV_JSON": '["/bin/echo","ok"]',
                }
            )
            res2 = subprocess.run([sys.executable, "-B", str(RUNNER_PATH), "2"], env=env2, capture_output=True, text=True, timeout=10)
            self.assertEqual(res2.returncode, 78)
            saved_job2 = json.loads((jdir2 / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(saved_job2["status"], "error")
            self.assertIsNone(saved_job2.get("pid"))
            self.assertTrue((jdir2 / "response.md").is_file())

            # (b) Media download network/HTTP failure in poller.poll_once must NOT crash poller and must mask bot token
            mods = import_tg_pkg()
            poller = mods["poller"]
            cfg_poll = mods["bridge"].load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}), require_bot_token=True)
            sent_texts: list[str] = []

            def failing_getfile_caller(_cfg: Any, method: str, payload: dict[str, Any], _timeout: float) -> dict[str, Any]:
                if method == "getUpdates":
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 501,
                                "message": {
                                    "message_id": 99,
                                    "chat": {"id": int(SYNTH_OWNER_ID), "type": "private"},
                                    "from": {"id": int(SYNTH_OWNER_ID), "is_bot": False},
                                    "photo": [{"file_id": "broken_net_photo", "file_size": 128}],
                                    "caption": "inspect screenshot",
                                },
                            }
                        ],
                    }
                if method == "getFile":
                    raise RuntimeError(f"Connection reset on https://api.telegram.org/bot{SYNTH_BOT_TOKEN}/getFile")
                if method == "sendMessage":
                    sent_texts.append(str(payload.get("text") or ""))
                    return {"ok": True, "result": {"message_id": 100}}
                return {"ok": True, "result": {}}

            processed = poller.poll_once(cfg_poll, api_caller=failing_getfile_caller)
            self.assertEqual(processed, 1)
            self.assertEqual(len(sent_texts), 1)
            self.assertNotIn("TEST_TOKEN_SYNTHETIC", sent_texts[0])
            self.assertIn("123456:[REDACTED]", sent_texts[0])
        finally:
            tg.close()

    def test_27_managed_subprocess_drains_large_stdout_and_stderr_without_pipe_deadlock(self) -> None:
        mods = import_tg_pkg()
        runner = mods["runner"]
        jdir = self.state_dir / "jobs" / "27"
        (jdir / "out").mkdir(parents=True, exist_ok=True)
        job_obj: dict[str, Any] = {"id": "27", "status": "running", "child_pgid": None}
        (jdir / "job.json").write_text(json.dumps(job_obj), encoding="utf-8")

        out_size = 300 * 1024
        err_size = 160 * 1024
        heavy_writer = (
            "import sys\n"
            f"sys.stdout.write('O' * {out_size})\n"
            "sys.stdout.flush()\n"
            f"sys.stderr.write('E' * {err_size})\n"
            "sys.stderr.flush()\n"
        )
        t0 = time.monotonic()
        rc, out_str, err_str, timed_out, cancelled = runner._run_managed_subprocess(
            [sys.executable, "-B", "-c", heavy_writer],
            cwd=self.ws_a,
            job_dir=jdir,
            job=job_obj,
            timeout_sec=5,
            grace_sec=0.25,
            cancel_check_fn=lambda: False,
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(timed_out, f"Subprocess deadlocked on >64KiB OS pipe (elapsed={elapsed:.2f}s)")
        self.assertFalse(cancelled)
        self.assertEqual(rc, 0)
        self.assertEqual(len(out_str), out_size)
        self.assertEqual(len(err_str), err_size)
        self.assertEqual(out_str[:8], "OOOOOOOO")
        self.assertEqual(err_str[-8:], "EEEEEEEE")

    def test_28_job_meta_lock_prevents_spawn_job_from_clobbering_fast_runner_state(self) -> None:
        mods = import_tg_pkg()
        bridge = mods["bridge"]

        # Verify bridge exposes job_meta_lock / update_job_json and preserves fast-finished or running job.json
        self.assertTrue(hasattr(bridge, "job_meta_lock"), "bridge must expose job_meta_lock")
        self.assertTrue(hasattr(bridge, "update_job_json"), "bridge must expose update_job_json")
        self.assertTrue(hasattr(bridge, "_attach_spawned_runner_pid"), "bridge must expose _attach_spawned_runner_pid")

        # (a) Simulate runner already completed (status='done', pid=None, conversation_id='conv-fast') before parent attaches PID
        jdir_done = self.state_dir / "jobs" / "101"
        (jdir_done / "out").mkdir(parents=True, exist_ok=True)
        (jdir_done / "job.json").write_text(
            json.dumps(
                {
                    "id": "101",
                    "status": "done",
                    "pid": None,
                    "pgid": None,
                    "child_pgid": None,
                    "conversation_id": "conv-fast",
                }
            ),
            encoding="utf-8",
        )
        bridge._attach_spawned_runner_pid(jdir_done, 99991)
        after_done = json.loads((jdir_done / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(after_done["status"], "done")
        self.assertIsNone(after_done["pid"])
        self.assertEqual(after_done["conversation_id"], "conv-fast")
        self.assertTrue((jdir_done / "job_meta.lock").is_file())
        self.assertFalse((jdir_done / "job.lock").exists(), "bridge.py must NEVER touch job.lock")

        # (b) Simulate runner already running with child_pgid=42424 before parent attaches PID
        jdir_run = self.state_dir / "jobs" / "102"
        (jdir_run / "out").mkdir(parents=True, exist_ok=True)
        (jdir_run / "job.json").write_text(
            json.dumps(
                {
                    "id": "102",
                    "status": "running",
                    "pid": 55551,
                    "pgid": 55551,
                    "child_pgid": 42424,
                    "conversation_id": "",
                }
            ),
            encoding="utf-8",
        )
        bridge._attach_spawned_runner_pid(jdir_run, 55551)
        after_run = json.loads((jdir_run / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(after_run["status"], "running")
        self.assertEqual(after_run["child_pgid"], 42424)

    def test_29_cross_backend_q_isolation_error_guard_and_resume_inline_plan_mode(self) -> None:
        tg = MockTelegramServer()
        llm = MockOpenAiServer(delay_sec=0.0, reply_text="Local Qwen quick answer")
        try:
            mods = import_tg_pkg()
            bridge = mods["bridge"]
            runner = mods["runner"]

            # (1) AGENT_BACKEND=agy: active agy session #1 survives /q (#2, openai_local), and /r 2 routes to openai_local
            env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_BACKEND": "agy",
                    "OPENAI_LOCAL_BASE_URL": llm.base_url,
                    "TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true",
                }
            )
            cfg_stub = bridge.load_bridge_config(env)

            # Seed active agy job #1
            ack1 = bridge.handle_owner_text(cfg_stub, "inspect main architecture")
            self.assertIn("#1", ack1)
            j1_file = self.state_dir / "jobs" / "1" / "job.json"
            j1 = json.loads(j1_file.read_text(encoding="utf-8"))
            self.assertEqual(j1["backend"], "agy")
            j1["status"] = "done"
            j1["conversation_id"] = "agy-session-main-1"
            j1["finished_ts"] = time.time()
            j1_file.write_text(json.dumps(j1), encoding="utf-8")
            runner.update_state_on_finish(cfg_stub, "main", "1", "agy-session-main-1", j1["finished_ts"])

            # Run real runner.py for /q (#2 -> openai_local)
            env_real_runner = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_BACKEND": "agy",
                    "OPENAI_LOCAL_BASE_URL": llm.base_url,
                }
            )
            cfg_real = bridge.load_bridge_config(env_real_runner)
            ack2 = bridge.handle_owner_text(cfg_real, "/q quick local calculation", spawn_env=env_real_runner)
            self.assertIn("#2", ack2)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                j2 = json.loads((self.state_dir / "jobs" / "2" / "job.json").read_text(encoding="utf-8"))
                if j2.get("status") == "done":
                    break
                time.sleep(0.04)
            j2 = json.loads((self.state_dir / "jobs" / "2" / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(j2["status"], "done")
            self.assertEqual(j2["backend"], "openai_local")
            self.assertEqual(j2["conversation_id"], "openai-branch")

            # Next plain message in agy (#3) MUST continue #1 ('agy-session-main-1'), NOT 'openai-branch'!
            ack3 = bridge.handle_owner_text(cfg_stub, "now inspect database module")
            self.assertIn("#3", ack3)
            j3 = json.loads((self.state_dir / "jobs" / "3" / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(j3["backend"], "agy")
            self.assertEqual(j3["parent_id"], "1")
            self.assertEqual(j3["conversation_id"], "agy-session-main-1")

            # Mark #3 done, then explicitly resume /q job #2 via '/r 2 clarify formula' -> must route to openai_local!
            j3["status"] = "done"
            j3["conversation_id"] = "agy-session-main-3"
            j3["finished_ts"] = time.time()
            (self.state_dir / "jobs" / "3" / "job.json").write_text(json.dumps(j3), encoding="utf-8")
            ack4 = bridge.handle_owner_text(cfg_stub, "/r 2 clarify formula")
            self.assertIn("#4", ack4)
            j4 = json.loads((self.state_dir / "jobs" / "4" / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(j4["backend"], "openai_local")
            self.assertEqual(j4["parent_id"], "2")
            self.assertEqual(j4["conversation_id"], "openai-branch")

            # Error status must NOT poison active_job_id
            failing_agy = self.root / "failing_agy.py"
            failing_agy.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n", encoding="utf-8")
            failing_agy.chmod(0o755)
            env_fail = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_BACKEND": "agy",
                    "AGY_BIN": str(failing_agy),
                }
            )
            cfg_fail = bridge.load_bridge_config(env_fail)
            bridge.handle_owner_text(cfg_fail, "/new")
            ack5 = bridge.handle_owner_text(cfg_fail, "trigger failing agy run", spawn_env=env_fail)
            self.assertIn("#5", ack5)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                j5 = json.loads((self.state_dir / "jobs" / "5" / "job.json").read_text(encoding="utf-8"))
                if j5.get("status") == "error":
                    break
                time.sleep(0.04)
            j5 = json.loads((self.state_dir / "jobs" / "5" / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(j5["status"], "error")
            st_after_err = json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertNotEqual(st_after_err["scopes"]["main"].get("active_job_id"), "5")

            # (2) AGENT_ALLOW_WRITE=1: '/r <work_id> plan только посмотри' MUST run in mode='plan' without command(*) or write_file
            env_write = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_BACKEND": "agy",
                    "AGENT_ALLOW_WRITE": "1",
                    "TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true",
                }
            )
            cfg_write = bridge.load_bridge_config(env_write)
            j6_dir = self.state_dir / "jobs" / "6"
            (j6_dir / "out").mkdir(parents=True, exist_ok=True)
            (j6_dir / "job.json").write_text(
                json.dumps(
                    {
                        "id": "6",
                        "status": "done",
                        "backend": "agy",
                        "mode": "work",
                        "workspace": "alpha",
                        "cwd": str(self.ws_a),
                        "conversation_id": "agy-work-conv-6",
                        "finished_ts": time.time(),
                    }
                ),
                encoding="utf-8",
            )
            ack7 = bridge.handle_owner_text(cfg_write, "/r 6 plan только посмотри")
            self.assertIn("#7", ack7)
            j7 = json.loads((self.state_dir / "jobs" / "7" / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(j7["mode"], "plan")
            self.assertEqual(j7["conversation_id"], "agy-work-conv-6")
            cmd7, settings7 = runner.build_agy_command(
                cfg_write,
                j7["mode"],
                j7["model_id"],
                Path(j7["cwd"]),
                self.state_dir / "jobs" / "7" / "out",
                j7["conversation_id"],
                j7["prompt"],
            )
            self.assertEqual(cmd7[1:3], ["--mode", "plan"])
            self.assertFalse(any("command(" in r for r in settings7["permissions"]["allow"]))
            self.assertFalse(any("write_file(" in r for r in settings7["permissions"]["allow"]))
        finally:
            llm.close()
            tg.close()

    def test_30_get_file_prunes_heavy_and_secret_directories_via_os_walk(self) -> None:
        from unittest import mock

        mods = import_tg_pkg()
        bridge = mods["bridge"]
        tg = MockTelegramServer()
        try:
            # Create decoy matching files inside heavy directories that must be pruned before descent
            for pruned_rel in (
                "node_modules/pkg/quarterly_report.pdf",
                ".venv/lib/quarterly_report.pdf",
                ".git/objects/quarterly_report.pdf",
            ):
                p = self.ws_a / pruned_rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"%PDF-1.4 decoy")

            legit = self.ws_a / "docs" / "quarterly_report.pdf"
            legit.parent.mkdir(parents=True, exist_ok=True)
            legit.write_bytes(b"%PDF-1.4 legit")

            cfg = bridge.load_bridge_config(self._base_env({"TELEGRAM_API_BASE": tg.api_base}))
            visited_roots: list[str] = []
            real_walk = os.walk

            def spy_walk(top: Any, *args: Any, **kwargs: Any):
                for root_s, dirs, files in real_walk(top, *args, **kwargs):
                    visited_roots.append(str(root_s))
                    yield root_s, dirs, files

            with mock.patch.object(bridge.os, "walk", side_effect=spy_walk):
                res_found = bridge.handle_owner_text(cfg, "/get quarterly_report.pdf")
                res_missing = bridge.handle_owner_text(cfg, "/get nonexistent_artifact_9911.pdf")

            self.assertIn("quarterly_report.pdf", res_found)
            self.assertIn("not found", res_missing.lower())
            self.assertGreater(len(visited_roots), 0, "_handle_get_file must use os.walk instead of rglob")
            for vr in visited_roots:
                parts = Path(vr).parts
                self.assertNotIn("node_modules", parts, f"os.walk descended into node_modules: {vr}")
                self.assertNotIn(".venv", parts, f"os.walk descended into .venv: {vr}")
                self.assertNotIn(".git", parts, f"os.walk descended into .git: {vr}")
        finally:
            tg.close()

    def test_31_slash_forced_mode_never_hijacked_by_leading_work_or_plan_english_word(self) -> None:
        mods = import_tg_pkg()
        bridge = mods["bridge"]
        runner = mods["runner"]

        # (1) AGENT_ALLOW_WRITE=1: '/plan work through migration' MUST stay mode='plan' with full prompt
        cfg_w = bridge.load_bridge_config(
            self._base_env({"AGENT_ALLOW_WRITE": "1", "TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true"})
        )
        ack1 = bridge.handle_owner_text(cfg_w, "/plan work through migration")
        self.assertIn("#1", ack1)
        j1 = json.loads((self.state_dir / "jobs" / "1" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j1["mode"], "plan")
        self.assertEqual(j1["prompt"], "work through migration")
        cmd1, settings1 = runner.build_agy_command(
            cfg_w,
            j1["mode"],
            j1["model_id"],
            Path(j1["cwd"]),
            self.state_dir / "jobs" / "1" / "out",
            "",
            j1["prompt"],
        )
        self.assertEqual(cmd1[1:3], ["--mode", "plan"])
        self.assertFalse(any("command(" in r for r in settings1["permissions"]["allow"]))
        self.assertFalse(any("write_file(" in r for r in settings1["permissions"]["allow"]))

        # Mark #1 done so main chat isn't busy, then test (3): '/work plan and implement cache' -> mode='work'
        j1["status"] = "done"
        j1["finished_ts"] = time.time()
        (self.state_dir / "jobs" / "1" / "job.json").write_text(json.dumps(j1), encoding="utf-8")

        ack2 = bridge.handle_owner_text(cfg_w, "/work plan and implement cache")
        self.assertIn("#2", ack2)
        j2 = json.loads((self.state_dir / "jobs" / "2" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j2["mode"], "work")
        self.assertEqual(j2["prompt"], "plan and implement cache")
        j2["status"] = "done"
        j2["finished_ts"] = time.time()
        (self.state_dir / "jobs" / "2" / "job.json").write_text(json.dumps(j2), encoding="utf-8")

        # (2) Default AGENT_ALLOW_WRITE=0: '/plan work out retry backoff' and '/q work through this traceback' succeed in plan mode
        cfg_ro = bridge.load_bridge_config(self._base_env({"TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true"}))
        bridge.handle_owner_text(cfg_ro, "/new")
        ack3 = bridge.handle_owner_text(cfg_ro, "/plan work out retry backoff")
        self.assertIn("#3", ack3)
        j3 = json.loads((self.state_dir / "jobs" / "3" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j3["mode"], "plan")
        self.assertEqual(j3["prompt"], "work out retry backoff")
        j3["status"] = "done"
        j3["finished_ts"] = time.time()
        (self.state_dir / "jobs" / "3" / "job.json").write_text(json.dumps(j3), encoding="utf-8")

        ack4 = bridge.handle_owner_text(cfg_ro, "/q work through this traceback")
        self.assertIn("#4", ack4)
        j4 = json.loads((self.state_dir / "jobs" / "4" / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(j4["mode"], "plan")
        self.assertEqual(j4["backend"], "openai_local")
        self.assertEqual(j4["prompt"], "work through this traceback")

    def test_32_openai_local_api_key_is_never_persisted_to_state_dir_files(self) -> None:
        tg = MockTelegramServer()
        llm = MockOpenAiServer(delay_sec=0.0, reply_text="Secret-free disk check OK")
        try:
            mods = import_tg_pkg()
            bridge = mods["bridge"]
            canary_key = "sk-canary" + "-local-secret-887766"
            env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "OPENAI_LOCAL_BASE_URL": llm.base_url,
                    "OPENAI_LOCAL_API_KEY": canary_key,
                }
            )
            cfg = bridge.load_bridge_config(env)
            ack = bridge.handle_owner_text(cfg, "/q verify key hygiene", spawn_env=env)
            self.assertIn("#1", ack)

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                j = json.loads((self.state_dir / "jobs" / "1" / "job.json").read_text(encoding="utf-8"))
                if j.get("status") == "done":
                    break
                time.sleep(0.04)
            j = json.loads((self.state_dir / "jobs" / "1" / "job.json").read_text(encoding="utf-8"))
            self.assertEqual(j["status"], "done")
            self.assertEqual(llm.auth_headers, [f"Bearer {canary_key}"])

            req_json_path = self.state_dir / "jobs" / "1" / "openai_request.json"
            self.assertTrue(req_json_path.is_file())
            self.assertEqual(req_json_path.stat().st_mode & 0o777, 0o600)

            state_files = [p for p in self.state_dir.rglob("*") if p.is_file()]
            self.assertGreaterEqual(len(state_files), 4)
            for sf in state_files:
                content = sf.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn(
                    canary_key,
                    content,
                    f"OPENAI_LOCAL_API_KEY leaked onto disk in {sf}",
                )
        finally:
            llm.close()
            tg.close()

    def test_33_runner_updates_state_before_publishing_terminal_job_status(self) -> None:
        from unittest import mock

        tg = MockTelegramServer()
        try:
            mods = import_tg_pkg()
            bridge = mods["bridge"]
            runner = mods["runner"]

            ok_agy = self.root / "ok_agy_order.py"
            ok_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json\n"
                "print(json.dumps({'status': 'SUCCESS', 'conversation_id': 'conv-order-1', 'response': 'ok'}))\n",
                encoding="utf-8",
            )
            ok_agy.chmod(0o755)

            fail_agy = self.root / "fail_agy_order.py"
            fail_agy.write_text(
                "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('failed\\n')\nsys.exit(1)\n",
                encoding="utf-8",
            )
            fail_agy.chmod(0o755)

            base_env = self._base_env(
                {
                    "TELEGRAM_API_BASE": tg.api_base,
                    "AGENT_BACKEND": "agy",
                    "TELEGRAM_BRIDGE_RUNNER_BIN": "/bin/true",
                }
            )
            cfg = bridge.load_bridge_config(base_env)

            observed_active_on_terminal_sync: dict[str, tuple[str, float]] = {}
            real_sync = runner._sync_job_fields
            terminal_statuses = {"done", "error", "stopped", "timeout"}

            def spy_sync(job_dir: Path, job: dict[str, Any], updates: Any) -> dict[str, Any]:
                st_val = updates.get("status") if isinstance(updates, dict) else None
                if st_val in terminal_statuses:
                    state_now = json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))
                    sc_main = state_now["scopes"]["main"]
                    observed_active_on_terminal_sync[job_dir.name] = (
                        str(sc_main.get("active_job_id") or ""),
                        float(sc_main.get("active_updated_ts") or 0.0),
                    )
                return real_sync(job_dir, job, updates)

            def run_runner_in_process(job_id: str, agy_bin: Path, allow_write: str = "0") -> int:
                run_env = self._base_env(
                    {
                        "TELEGRAM_API_BASE": tg.api_base,
                        "AGENT_BACKEND": "agy",
                        "AGY_BIN": str(agy_bin),
                        "AGENT_ALLOW_WRITE": allow_write,
                    }
                )
                with mock.patch.dict(os.environ, run_env, clear=True):
                    with mock.patch.object(runner, "_sync_job_fields", side_effect=spy_sync):
                        return runner.main([job_id])

            # 1) 'done' path: job #1 updates active_updated_ts >= finished_ts BEFORE terminal job.json write
            ack1 = bridge.handle_owner_text(cfg, "first successful run")
            self.assertIn("#1", ack1)
            j1_before = json.loads((self.state_dir / "jobs" / "1" / "job.json").read_text(encoding="utf-8"))
            spawn_ts_1 = float(
                json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))["scopes"]["main"][
                    "active_updated_ts"
                ]
            )
            time.sleep(0.02)
            rc1 = run_runner_in_process("1", ok_agy)
            self.assertEqual(rc1, 0)
            self.assertEqual(j1_before["status"], "starting")
            act_id_1, act_ts_1 = observed_active_on_terminal_sync["1"]
            self.assertEqual(act_id_1, "1")
            self.assertGreater(
                act_ts_1,
                spawn_ts_1,
                "update_state_on_finish must update active_updated_ts BEFORE publishing status='done' to job.json",
            )

            # 2) 'error' path (agent non-zero exit): active_job_id must already be rolled back from '2' to '1' BEFORE status='error'
            ack2 = bridge.handle_owner_text(cfg, "second failing run")
            self.assertIn("#2", ack2)
            self.assertEqual(
                json.loads((self.state_dir / "state.json").read_text(encoding="utf-8"))["scopes"]["main"]["active_job_id"],
                "2",
            )
            rc2 = run_runner_in_process("2", fail_agy)
            self.assertEqual(rc2, 1)
            act_id_2, _ = observed_active_on_terminal_sync["2"]
            self.assertEqual(
                act_id_2,
                "1",
                "state.json active_job_id must already be rolled back from '2' to '1' BEFORE publishing status='error'",
            )

            # 3) 'stopped' path (pre-start cancel.flag): active_job_id must already be rolled back from '3' to '1' BEFORE status='stopped'
            ack3 = bridge.handle_owner_text(cfg, "third pre-cancelled run")
            self.assertIn("#3", ack3)
            (self.state_dir / "jobs" / "3" / "cancel.flag").write_text("1", encoding="utf-8")
            rc3 = run_runner_in_process("3", ok_agy)
            self.assertEqual(rc3, 1)
            act_id_3, _ = observed_active_on_terminal_sync["3"]
            self.assertEqual(
                act_id_3,
                "1",
                "state.json active_job_id must already be rolled back from '3' to '1' BEFORE publishing status='stopped'",
            )

            # 4) 'except ConfigError' path (invalid cwd outside ALLOWED_WORKSPACES): rolled back BEFORE status='error'
            ack4 = bridge.handle_owner_text(cfg, "fourth config-error run")
            self.assertIn("#4", ack4)
            j4_path = self.state_dir / "jobs" / "4" / "job.json"
            j4_data = json.loads(j4_path.read_text(encoding="utf-8"))
            j4_data["cwd"] = str(self.root)
            j4_path.write_text(json.dumps(j4_data), encoding="utf-8")
            rc4 = run_runner_in_process("4", ok_agy)
            self.assertEqual(rc4, 78)
            act_id_4, _ = observed_active_on_terminal_sync["4"]
            self.assertEqual(
                act_id_4,
                "1",
                "state.json active_job_id must already be rolled back from '4' to '1' BEFORE publishing ConfigError status='error'",
            )
        finally:
            tg.close()


if __name__ == "__main__":
    unittest.main()
