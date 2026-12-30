from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BRIDGE_PATH = Path(__file__).resolve().parents[1] / "vllm_bridge.py"


def load_vllm_bridge():
    spec = importlib.util.spec_from_file_location("vllm_bridge_mod", BRIDGE_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {BRIDGE_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["vllm_bridge_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def send_raw_http(port: int, payload: bytes, recv_timeout: float = 5.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=recv_timeout) as sock:
        sock.settimeout(recv_timeout)
        sock.sendall(payload)
        chunks: list[bytes] = []
        while True:
            try:
                data = sock.recv(65536)
            except socket.timeout:
                break
            if not data:
                break
            chunks.append(data)
            joined = b"".join(chunks)
            if b"\r\n\r\n" in joined:
                head, _, body = joined.partition(b"\r\n\r\n")
                cl = None
                close_conn = False
                for line in head.split(b"\r\n")[1:]:
                    low = line.lower()
                    if low.startswith(b"content-length:"):
                        cl = int(line.split(b":", 1)[1].strip())
                    if low.startswith(b"connection:") and b"close" in low:
                        close_conn = True
                if cl is not None and len(body) >= cl and not close_conn:
                    break
        return b"".join(chunks)


def read_one_http_response(sock: socket.socket) -> tuple[int, dict[str, str], bytes]:
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("EOF before response headers")
        buf += chunk
    head_bytes, _, rest = buf.partition(b"\r\n\r\n")
    lines = head_bytes.decode("iso-8859-1").split("\r\n")
    status_code = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    if headers.get("transfer-encoding", "").lower() == "chunked":
        raw_buf = rest
        out = bytearray()
        while True:
            while b"\r\n" not in raw_buf:
                more = sock.recv(65536)
                if not more:
                    raise ConnectionError("EOF inside chunked response")
                raw_buf += more
            size_line, _, raw_buf = raw_buf.partition(b"\r\n")
            size = int(size_line.split(b";", 1)[0].strip(), 16)
            if size == 0:
                while not raw_buf.startswith(b"\r\n") and b"\r\n\r\n" not in (b"\r\n" + raw_buf):
                    more = sock.recv(65536)
                    if not more:
                        break
                    raw_buf += more
                break
            while len(raw_buf) < size + 2:
                more = sock.recv(65536)
                if not more:
                    raise ConnectionError("EOF reading chunk data")
                raw_buf += more
            out.extend(raw_buf[:size])
            raw_buf = raw_buf[size + 2 :]
        return status_code, headers, bytes(out)

    cl = int(headers.get("content-length", "0"))
    body = rest
    while len(body) < cl:
        more = sock.recv(65536)
        if not more:
            break
        body += more
    return status_code, headers, body[:cl]


class MockUpstreamServer:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.metrics_status: int = 200
        self.metrics_body: bytes = (
            b"# HELP vllm:num_requests_running Running requests\n"
            b"# TYPE vllm:num_requests_running gauge\n"
            b"vllm:num_requests_running 0\n"
            b"vllm:num_requests_waiting 0\n"
        )
        self.metrics_chunked: bool = False
        self.sse_chunks: list[bytes] | None = None

        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _record(self, body: bytes) -> None:
                raw_headers = {k: v for k, v in self.headers.items()}
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": raw_headers,
                        "raw_header_lines": [str(line).strip() for line in self.headers.as_string().splitlines() if line.strip()],
                        "body": body,
                    }
                )

            def do_GET(self) -> None:
                self._record(b"")
                if self.path.startswith("/metrics"):
                    if outer.metrics_chunked:
                        self.send_response(outer.metrics_status)
                        self.send_header("Content-Type", "text/plain; version=0.0.4")
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        mid = max(1, len(outer.metrics_body) // 2)
                        for part in (outer.metrics_body[:mid], outer.metrics_body[mid:]):
                            if part:
                                self.wfile.write(f"{len(part):x}\r\n".encode("ascii") + part + b"\r\n")
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                        return
                    self.send_response(outer.metrics_status)
                    self.send_header("Content-Type", "text/plain; version=0.0.4")
                    self.send_header("Content-Length", str(len(outer.metrics_body)))
                    self.end_headers()
                    try:
                        self.wfile.write(outer.metrics_body)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    return

                payload = json.dumps({"object": "list", "data": [{"id": "mock-model"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(cl) if cl > 0 else b""
                self._record(body)

                if outer.sse_chunks is not None and self.path.endswith("/stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    for chunk in outer.sse_chunks:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return

                resp = json.dumps({"ok": True, "echo": json.loads(body.decode("utf-8")) if body else None}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class RunningBridgeProcess:
    def __init__(self, env_overrides: dict[str, str]) -> None:
        self.port = free_port()
        env = os.environ.copy()
        for k in list(env.keys()):
            if k.startswith("VLLM_"):
                del env[k]
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["VLLM_BRIDGE_HOST"] = "127.0.0.1"
        env["VLLM_BRIDGE_PORT"] = str(self.port)
        env.update(env_overrides)
        self.proc = subprocess.Popen(
            [sys.executable, "-B", str(BRIDGE_PATH)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = time.monotonic() + 5.0
        ready = False
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    ready = True
                    break
            except OSError:
                time.sleep(0.04)
        if not ready:
            out, err = self.proc.communicate(timeout=2)
            raise RuntimeError(f"vllm_bridge failed to listen on {self.port}: rc={self.proc.returncode} out={out} err={err}")

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=2)
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()


class VllmBridgeTests(unittest.TestCase):
    def test_01_passthrough_defaults_preserve_payload_and_max_tokens_1(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess(
            {
                "VLLM_UPSTREAM_HOST": "127.0.0.1",
                "VLLM_UPSTREAM_PORT": str(upstream.port),
            }
        )
        try:
            payload = {"model": "any-foreign-model", "max_tokens": 1, "messages": [{"role": "user", "content": "ping"}]}
            body = json.dumps(payload).encode("utf-8")
            raw = (
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"host: 127.0.0.1\r\n"
                b"content-type: application/json\r\n"
                + f"content-length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            resp = send_raw_http(bridge.port, raw)
            self.assertIn(b"HTTP/1.1 200", resp)
            self.assertEqual(len(upstream.requests), 1)
            forwarded = json.loads(upstream.requests[0]["body"].decode("utf-8"))
            self.assertEqual(forwarded, payload)
            self.assertNotIn("top_k", forwarded)
            self.assertNotIn("repetition_penalty", forwarded)
            self.assertNotIn("temperature", forwarded)
            self.assertNotIn("chat_template_kwargs", forwarded)
        finally:
            bridge.close()
            upstream.close()

    def test_02_canonicalizes_lowercase_headers_and_rewrites_host(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess(
            {
                "VLLM_UPSTREAM_HOST": "127.0.0.1",
                "VLLM_UPSTREAM_PORT": str(upstream.port),
            }
        )
        try:
            body = b'{"model":"m","messages":[]}'
            raw = (
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"host: wrong-client-host.local:9999\r\n"
                b"authorization: Bearer synth-key\r\n"
                b"content-type: application/json\r\n"
                + f"content-length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            resp = send_raw_http(bridge.port, raw)
            self.assertIn(b"HTTP/1.1 200", resp)
            req = upstream.requests[0]
            self.assertEqual(req["headers"].get("Host"), f"127.0.0.1:{upstream.port}")
            self.assertEqual(req["headers"].get("Authorization"), "Bearer synth-key")
            self.assertEqual(req["headers"].get("Content-Length"), str(len(body)))
        finally:
            bridge.close()
            upstream.close()

    def test_03_model_aliases_thinking_sampling_and_token_clamps_when_enabled(self) -> None:
        mod = load_vllm_bridge()
        cfg = mod.BridgeConfig(
            listen_host="127.0.0.1",
            listen_port=8096,
            allow_remote=False,
            upstream_host="127.0.0.1",
            upstream_port=8000,
            enable_thinking="false",
            min_output_tokens=512,
            max_output_tokens=4096,
            default_sampling={"temperature": 0.7, "top_p": 0.8, "top_k": 20, "repetition_penalty": 1.05},
            model_aliases={"qwen-local": "Qwen/Qwen3-Coder-30B-A3B-Instruct"},
        )
        raw = json.dumps(
            {
                "model": "qwen-local",
                "max_tokens": 64,
                "max_completion_tokens": 99999,
                "messages": [{"role": "user", "content": "write tests"}],
            }
        ).encode("utf-8")
        rewritten = json.loads(mod.rewrite_request_body(raw, cfg).decode("utf-8"))
        self.assertEqual(rewritten["model"], "Qwen/Qwen3-Coder-30B-A3B-Instruct")
        self.assertEqual(rewritten["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(rewritten["temperature"], 0.7)
        self.assertEqual(rewritten["top_k"], 20)
        self.assertEqual(rewritten["repetition_penalty"], 1.05)
        self.assertEqual(rewritten["max_tokens"], 512)
        self.assertEqual(rewritten["max_completion_tokens"], 4096)

    def test_04_non_loopback_bind_exits_78_without_allow_remote(self) -> None:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["VLLM_BRIDGE_HOST"] = "0.0.0.0"
        env["VLLM_BRIDGE_PORT"] = str(free_port())
        env.pop("VLLM_BRIDGE_ALLOW_REMOTE", None)
        res = subprocess.run([sys.executable, "-B", str(BRIDGE_PATH)], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(res.returncode, 78)
        self.assertIn("VLLM_BRIDGE_ALLOW_REMOTE=1", res.stderr)

    def test_05_allow_remote_flag_permits_non_loopback_validation(self) -> None:
        mod = load_vllm_bridge()
        self.assertTrue(mod.is_loopback_host("127.0.0.1"))
        self.assertTrue(mod.is_loopback_host("127.25.0.9"))
        self.assertTrue(mod.is_loopback_host("::1"))
        self.assertTrue(mod.is_loopback_host("localhost"))
        self.assertFalse(mod.is_loopback_host("0.0.0.0"))
        cfg = mod.load_config_from_env({"VLLM_BRIDGE_HOST": "0.0.0.0", "VLLM_BRIDGE_ALLOW_REMOTE": "1"})
        self.assertEqual(cfg.listen_host, "0.0.0.0")
        self.assertTrue(cfg.allow_remote)

    def test_06_rejects_simultaneous_cl_and_te_with_400(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            smuggle = (
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Length: 5\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                b"0\r\n\r\n"
            )
            resp = send_raw_http(bridge.port, smuggle)
            self.assertTrue(resp.startswith(b"HTTP/1.1 400"), f"Expected 400, got: {resp!r}")
            self.assertEqual(len(upstream.requests), 0)
        finally:
            bridge.close()
            upstream.close()

    def test_07_rejects_duplicate_or_invalid_content_length_with_400(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            cases = [
                b"POST /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}",
                b"POST /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -5\r\n\r\n",
                b"POST /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 12abc\r\n\r\n",
            ]
            for raw in cases:
                resp = send_raw_http(bridge.port, raw)
                self.assertTrue(resp.startswith(b"HTTP/1.1 400"), f"Expected 400 for {raw!r}, got {resp!r}")
            self.assertEqual(len(upstream.requests), 0)
        finally:
            bridge.close()
            upstream.close()

    def test_08_rejects_compound_or_duplicate_transfer_encoding_with_400(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            cases = [
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n",
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: deflate\r\n\r\n",
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            ]
            for raw in cases:
                resp = send_raw_http(bridge.port, raw)
                self.assertTrue(resp.startswith(b"HTTP/1.1 400"), f"Expected 400 for {raw!r}, got {resp!r}")
            self.assertEqual(len(upstream.requests), 0)
        finally:
            bridge.close()
            upstream.close()

    def test_09_rejects_malformed_or_oversized_headers_with_400(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            bad_space = b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nBad Header : val\r\n\r\n"
            resp1 = send_raw_http(bridge.port, bad_space)
            self.assertTrue(resp1.startswith(b"HTTP/1.1 400"))

            oversized = b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Pad: " + (b"A" * 70000) + b"\r\n\r\n"
            resp2 = send_raw_http(bridge.port, oversized)
            self.assertTrue(resp2.startswith(b"HTTP/1.1 400"))
            self.assertEqual(len(upstream.requests), 0)
        finally:
            bridge.close()
            upstream.close()

    def test_10_returns_413_on_content_length_exceeding_max_body_bytes(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess(
            {
                "VLLM_UPSTREAM_HOST": "127.0.0.1",
                "VLLM_UPSTREAM_PORT": str(upstream.port),
                "VLLM_MAX_BODY_BYTES": "128",
            }
        )
        try:
            big = b'{"data":"' + (b"x" * 200) + b'"}'
            raw = (
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(big)}\r\n\r\n".encode("ascii")
                + big
            )
            resp = send_raw_http(bridge.port, raw)
            self.assertTrue(resp.startswith(b"HTTP/1.1 413"), f"Expected 413, got {resp!r}")
            self.assertEqual(len(upstream.requests), 0)
        finally:
            bridge.close()
            upstream.close()

    def test_11_returns_413_on_chunked_stream_exceeding_max_body_bytes_without_race(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess(
            {
                "VLLM_UPSTREAM_HOST": "127.0.0.1",
                "VLLM_UPSTREAM_PORT": str(upstream.port),
                "VLLM_MAX_BODY_BYTES": "64",
            }
        )
        try:
            chunk = b"A" * 100
            raw = (
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                + f"{len(chunk):x}\r\n".encode("ascii")
                + chunk
                + b"\r\n0\r\n\r\n"
            )
            resp = send_raw_http(bridge.port, raw)
            self.assertTrue(resp.startswith(b"HTTP/1.1 413"), f"Expected 413, got {resp!r}")
            self.assertEqual(len(upstream.requests), 0)
        finally:
            bridge.close()
            upstream.close()

    def test_12_normalizes_valid_chunked_request_with_trailers_to_content_length(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess(
            {
                "VLLM_UPSTREAM_HOST": "127.0.0.1",
                "VLLM_UPSTREAM_PORT": str(upstream.port),
                "VLLM_MODEL_ALIASES_JSON": '{"alias-m":"real-m"}',
            }
        )
        try:
            p1 = b'{"model":"alias-m",'
            p2 = b'"messages":[]}'
            raw = (
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                + f"{len(p1):x}\r\n".encode("ascii")
                + p1
                + b"\r\n"
                + f"{len(p2):x}\r\n".encode("ascii")
                + p2
                + b"\r\n0\r\nX-Checksum: ok\r\n\r\n"
            )
            resp = send_raw_http(bridge.port, raw)
            self.assertIn(b"HTTP/1.1 200", resp)
            self.assertEqual(len(upstream.requests), 1)
            self.assertNotIn("Transfer-Encoding", upstream.requests[0]["headers"])
            forwarded = json.loads(upstream.requests[0]["body"].decode("utf-8"))
            self.assertEqual(forwarded["model"], "real-m")
        finally:
            bridge.close()
            upstream.close()

    def test_13_streams_sse_and_chunked_upstream_responses(self) -> None:
        upstream = MockUpstreamServer()
        upstream.sse_chunks = [
            b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n',
            b"data: [DONE]\n\n",
        ]
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            body = b'{"model":"m","stream":true,"messages":[]}'
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
                sock.sendall(
                    b"POST /v1/chat/completions/stream HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
                status, headers, sse_body = read_one_http_response(sock)
                self.assertEqual(status, 200)
                self.assertIn("text/event-stream", headers.get("content-type", ""))
                self.assertEqual(sse_body, b"".join(upstream.sse_chunks))
        finally:
            bridge.close()
            upstream.close()

    def test_14_dead_upstream_returns_502_and_connect_timeout_returns_504(self) -> None:
        closed_port = free_port()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(closed_port)})
        try:
            resp = send_raw_http(bridge.port, b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            self.assertTrue(resp.startswith(b"HTTP/1.1 502"), f"Expected 502, got {resp!r}")
        finally:
            bridge.close()

        mod = load_vllm_bridge()

        async def fake_timeout_connect(*_args: Any, **_kwargs: Any) -> Any:
            raise asyncio.TimeoutError()

        status_code, _body = asyncio.run(
            mod.probe_upstream_error_response(fake_timeout_connect, "127.0.0.1", closed_port, 0.1)
        )
        self.assertEqual(status_code, 504)

    def test_15_slots_works_on_2nd_and_3rd_keepalive_request_after_chat(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
                chat_body = b'{"model":"m","messages":[{"role":"user","content":"1"}]}'
                sock.sendall(
                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(chat_body)}\r\n\r\n".encode("ascii")
                    + chat_body
                )
                s1, _, _ = read_one_http_response(sock)
                self.assertEqual(s1, 200)

                # 2nd request on SAME keep-alive connection: GET /slots -> 200
                upstream.metrics_body = b"vllm:num_requests_running 0\nvllm:num_requests_waiting 0\n"
                sock.sendall(b"GET /slots HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                s2, _, b2 = read_one_http_response(sock)
                self.assertEqual(s2, 200)
                self.assertEqual(json.loads(b2.decode("utf-8"))[0]["is_processing"], False)

                # 3rd request on SAME keep-alive connection: GET /slots when busy -> 503
                upstream.metrics_body = b"vllm:num_requests_running 1\nvllm:num_requests_waiting 0\n"
                sock.sendall(b"GET /slots HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                s3, _, b3 = read_one_http_response(sock)
                self.assertEqual(s3, 503)
                self.assertEqual(json.loads(b3.decode("utf-8"))["error"]["code"], 503)
        finally:
            bridge.close()
            upstream.close()

    def test_16_slots_parses_chunked_metrics_metric_boundaries_and_unix_timestamps(self) -> None:
        upstream = MockUpstreamServer()
        upstream.metrics_chunked = True
        upstream.metrics_body = (
            b"# HELP vllm:num_requests_running Number of running requests\n"
            b"# TYPE vllm:num_requests_running gauge\n"
            b"vllm:num_requests_running_total 42 1735500000999\n"
            b"vllm:num_requests_waiting_extra{model=\"x\"} 15\n"
            b"vllm:num_requests_running 0.0 1735500000123\n"
            b'vllm:num_requests_waiting{model_name="qwen coder v1"} 0 1735500000123\n'
        )
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            resp = send_raw_http(bridge.port, b"GET /slots HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            self.assertTrue(resp.startswith(b"HTTP/1.1 200"), f"Expected 200, got {resp!r}")
        finally:
            bridge.close()
            upstream.close()

    def test_17_slots_returns_503_when_metrics_non_200_or_exceeds_4mb(self) -> None:
        upstream = MockUpstreamServer()
        upstream.metrics_status = 500
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            resp_500 = send_raw_http(bridge.port, b"GET /slots HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            self.assertTrue(resp_500.startswith(b"HTTP/1.1 503"))

            upstream.metrics_status = 200
            upstream.metrics_body = (b"# pad\n" * 800000) + b"vllm:num_requests_running 0\n"
            self.assertGreater(len(upstream.metrics_body), 4 * 1024 * 1024)
            resp_huge = send_raw_http(bridge.port, b"GET /slots HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
            self.assertTrue(resp_huge.startswith(b"HTTP/1.1 503"))
        finally:
            bridge.close()
            upstream.close()

    def test_18_midstream_upstream_disconnect_closes_cleanly_without_502_or_post_retry(self) -> None:
        counts = {"get": 0, "post": 0}
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(8)
        up_port = int(srv_sock.getsockname()[1])
        stop_ev = threading.Event()

        def raw_upstream_loop() -> None:
            srv_sock.settimeout(0.2)
            while not stop_ev.is_set():
                try:
                    conn, _ = srv_sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(2.0)
                    while not stop_ev.is_set():
                        buf = b""
                        while b"\r\n\r\n" not in buf:
                            try:
                                chunk = conn.recv(4096)
                            except OSError:
                                chunk = b""
                            if not chunk:
                                break
                            buf += chunk
                        if b"\r\n\r\n" not in buf:
                            break
                        head, _, rest = buf.partition(b"\r\n\r\n")
                        lines = head.decode("iso-8859-1").split("\r\n")
                        method, path_t, _ = lines[0].split(" ", 2)
                        cl = 0
                        for ln in lines[1:]:
                            if ln.lower().startswith("content-length:"):
                                cl = int(ln.split(":", 1)[1].strip())
                        while len(rest) < cl:
                            more = conn.recv(4096)
                            if not more:
                                break
                            rest += more

                        if method == "GET" and path_t == "/bad-cl":
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: text/plain\r\n"
                                b"Content-Length: not-a-number\r\n\r\n"
                                b"payload"
                            )
                            break
                        if method == "GET" and path_t == "/trunc":
                            counts["get"] += 1
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: text/plain\r\n"
                                b"Content-Length: 50\r\n\r\n"
                                b"0123456789"
                            )
                            break
                        if method == "GET" and path_t == "/v1/models":
                            counts["get"] += 1
                            ok_body = b'{"object":"list","data":[]}'
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: application/json\r\n"
                                + f"Content-Length: {len(ok_body)}\r\n".encode("ascii")
                                + b"Connection: keep-alive\r\n\r\n"
                                + ok_body
                            )
                            continue
                        if method == "POST":
                            counts["post"] += 1
                            conn.sendall(
                                b"HTTP/1.1 200 OK\r\n"
                                b"Content-Type: application/json\r\n"
                                b"Content-Length: 50\r\n\r\n"
                                b"ABCDEFGHIJ"
                            )
                            break

        t = threading.Thread(target=raw_upstream_loop, daemon=True)
        t.start()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(up_port)})
        try:
            # (a0) Malformed upstream Content-Length rejected with clean 502 BEFORE writing 200 headers
            raw_bad_cl = send_raw_http(bridge.port, b"GET /bad-cl HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            self.assertTrue(raw_bad_cl.startswith(b"HTTP/1.1 502"), f"Expected clean 502, got {raw_bad_cl!r}")
            self.assertNotIn(b"HTTP/1.1 200", raw_bad_cl)

            # (a) Truncated Content-Length: 50 after 10 bytes -> client receives exact 10 bytes + EOF, NO appended 502
            raw_a = send_raw_http(bridge.port, b"GET /trunc HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            _head_a, _, body_a = raw_a.partition(b"\r\n\r\n")
            self.assertEqual(body_a, b"0123456789")
            self.assertNotIn(b"HTTP/1.1 502", raw_a)

            # (b) Warmed keep-alive socket followed by truncated POST -> POST sent ONCE, exact 10 bytes + EOF
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
                sock.settimeout(3.0)
                sock.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                s1, _, _ = read_one_http_response(sock)
                self.assertEqual(s1, 200)

                post_payload = b'{"model":"m","messages":[]}'
                sock.sendall(
                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(post_payload)}\r\n\r\n".encode("ascii")
                    + post_payload
                )
                chunks: list[bytes] = []
                while True:
                    data = sock.recv(4096)
                    if not data:
                        break
                    chunks.append(data)
                raw_b = b"".join(chunks)

            self.assertEqual(counts["post"], 1, "Non-idempotent POST must NEVER be retried after dispatch")
            _head_b, _, body_b = raw_b.partition(b"\r\n\r\n")
            self.assertEqual(body_b, b"ABCDEFGHIJ")
            self.assertNotIn(b"HTTP/1.1 502", raw_b)
            self.assertEqual(raw_b.count(b"HTTP/1.1 200"), 1)
        finally:
            stop_ev.set()
            srv_sock.close()
            t.join(timeout=2)
            bridge.close()

    def test_19_head_slots_omits_body_and_preserves_keepalive_framing(self) -> None:
        upstream = MockUpstreamServer()
        bridge = RunningBridgeProcess({"VLLM_UPSTREAM_HOST": "127.0.0.1", "VLLM_UPSTREAM_PORT": str(upstream.port)})
        try:
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=5) as sock:
                sock.settimeout(3.0)

                # 1) HEAD /slots (200 OK): must carry non-zero Content-Length header and ZERO body bytes on wire
                upstream.metrics_body = b"vllm:num_requests_running 0\nvllm:num_requests_waiting 0\n"
                sock.sendall(b"HEAD /slots HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                time.sleep(0.05)
                wire1 = sock.recv(65536)
                head1, sep1, trailing1 = wire1.partition(b"\r\n\r\n")
                self.assertEqual(sep1, b"\r\n\r\n")
                self.assertTrue(head1.startswith(b"HTTP/1.1 200 OK"))
                self.assertIn(b"Content-Length: 42", head1)
                self.assertEqual(trailing1, b"", f"HEAD /slots must emit 0 body bytes on wire, got {trailing1!r}")

                # 2) HEAD /slots (503 Service Unavailable) on SAME keep-alive socket: ZERO body bytes on wire
                upstream.metrics_body = b"vllm:num_requests_running 2\nvllm:num_requests_waiting 0\n"
                sock.sendall(b"HEAD /slots HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                time.sleep(0.05)
                wire2 = sock.recv(65536)
                head2, sep2, trailing2 = wire2.partition(b"\r\n\r\n")
                self.assertEqual(sep2, b"\r\n\r\n")
                self.assertTrue(head2.startswith(b"HTTP/1.1 503 Service Unavailable"))
                self.assertEqual(trailing2, b"", f"HEAD /slots 503 must emit 0 body bytes on wire, got {trailing2!r}")

                # 3) Immediately follow with GET /v1/models on the SAME keep-alive socket
                sock.sendall(b"GET /v1/models HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                s3, _h3, b3 = read_one_http_response(sock)
                self.assertEqual(s3, 200)
                self.assertEqual(json.loads(b3.decode("utf-8"))["object"], "list")
        finally:
            bridge.close()
            upstream.close()

    def test_20_ipv6_loopback_bracket_normalization_and_rfc9110_host_header(self) -> None:
        mod = load_vllm_bridge()
        self.assertTrue(hasattr(mod, "format_host_header"), "vllm_bridge must expose format_host_header")
        self.assertEqual(mod.format_host_header("::1", 8000), "[::1]:8000")
        self.assertEqual(mod.format_host_header("[::1]", 8000), "[::1]:8000")
        self.assertEqual(mod.format_host_header("127.0.0.1", 8000), "127.0.0.1:8000")

        cfg = mod.load_config_from_env({"VLLM_BRIDGE_HOST": "[::1]", "VLLM_UPSTREAM_HOST": "[::1]"})
        self.assertEqual(cfg.listen_host, "::1")
        self.assertEqual(cfg.upstream_host, "::1")

        can_bind_v6 = False
        if socket.has_ipv6:
            try:
                with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
                    probe.bind(("::1", 0))
                    can_bind_v6 = True
            except OSError:
                can_bind_v6 = False

        if not can_bind_v6:
            return

        class ThreadingHTTPServerV6(ThreadingHTTPServer):
            address_family = socket.AF_INET6

        recorded_hosts: list[str] = []

        class V6Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                recorded_hosts.append(self.headers.get("Host", ""))
                if self.path.startswith("/metrics"):
                    body = b"vllm:num_requests_running 0\nvllm:num_requests_waiting 0\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b'{"object":"list","data":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        v6_up = ThreadingHTTPServerV6(("::1", 0), V6Handler)
        v6_up_port = int(v6_up.server_address[1])
        v6_thread = threading.Thread(target=v6_up.serve_forever, daemon=True)
        v6_thread.start()

        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s6:
            s6.bind(("::1", 0))
            bridge_v6_port = int(s6.getsockname()[1])

        env = os.environ.copy()
        for k in list(env.keys()):
            if k.startswith("VLLM_"):
                del env[k]
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["VLLM_BRIDGE_HOST"] = "[::1]"
        env["VLLM_BRIDGE_PORT"] = str(bridge_v6_port)
        env["VLLM_UPSTREAM_HOST"] = "::1"
        env["VLLM_UPSTREAM_PORT"] = str(v6_up_port)

        proc = subprocess.Popen(
            [sys.executable, "-B", str(BRIDGE_PATH)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("::1", bridge_v6_port), timeout=0.2):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.04)
            self.assertTrue(ready, f"vllm_bridge failed to bind [::1]:{bridge_v6_port}")

            with socket.create_connection(("::1", bridge_v6_port), timeout=5.0) as client_v6:
                client_v6.sendall(b"GET /v1/models HTTP/1.1\r\nHost: [::1]\r\n\r\n")
                st1, _, _ = read_one_http_response(client_v6)
                self.assertEqual(st1, 200)

                client_v6.sendall(b"GET /slots HTTP/1.1\r\nHost: [::1]\r\nConnection: close\r\n\r\n")
                st2, _, _ = read_one_http_response(client_v6)
                self.assertEqual(st2, 200)

            self.assertEqual(recorded_hosts, [f"[::1]:{v6_up_port}", f"[::1]:{v6_up_port}"])
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            v6_up.shutdown()
            v6_up.server_close()
            v6_thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
