#!/usr/bin/env python3
"""HTTP/1.1 header-canonicalizing and model-alias proxy for local vLLM / llama-proxy servers.

Features:
  - Non-invasive passthrough defaults (`VLLM_ENABLE_THINKING=passthrough`,
    `VLLM_MIN_OUTPUT_TOKENS=0`, `VLLM_MAX_OUTPUT_TOKENS=0`, `VLLM_DEFAULT_SAMPLING_JSON=""`).
  - Canonical `Title-Case` HTTP header serialization and `Host` header rewriting
    for strict upstream proxies that reject lowercase Node.js/undici header names.
  - Sequential HTTP/1.1 request-response keep-alive loop (zero concurrent socket write races).
  - Strict HTTP/1.1 framing protection against CL-CL, CL-TE, and TE-TE request smuggling.
  - Built-in `GET /slots` readiness probe backed by upstream Prometheus `/metrics` (`<= 4 MiB`),
    functional on every request of a persistent keep-alive connection.
  - Loopback-only bind enforcement (`exit 78` on non-loopback without `VLLM_BRIDGE_ALLOW_REMOTE=1`).
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

EX_CONFIG = 78
MAX_HEADER_BYTES = 65536
MAX_HEADER_COUNT = 128
MAX_TRAILER_BYTES = 16384
MAX_METRICS_BYTES = 4 * 1024 * 1024

HEADER_TOKEN_RE = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
ASCII_DIGITS_RE = re.compile(rb"^[0-9]+$")
HEX_DIGITS_RE = re.compile(rb"^[0-9a-fA-F]+$")
METHOD_RE = re.compile(rb"^[A-Z]+$")

HOP_BY_HOP_HEADERS = {
    b"connection",
    b"keep-alive",
    b"proxy-authenticate",
    b"proxy-authorization",
    b"proxy-connection",
    b"te",
    b"trailer",
    b"transfer-encoding",
    b"upgrade",
}
RETRYABLE_IDEMPOTENT_METHODS = {b"GET", b"HEAD", b"OPTIONS"}


class ConfigError(ValueError):
    """Raised on fatal startup configuration errors (maps to exit code 78)."""


class BadHttpRequest(ValueError):
    """Raised when a client violates HTTP/1.1 framing rules (maps to HTTP 400)."""


class PayloadTooLargeError(ValueError):
    """Raised when Content-Length or chunked stream exceeds VLLM_MAX_BODY_BYTES (maps to HTTP 413)."""


class UpstreamMidStreamError(ConnectionError):
    """Raised when upstream fails after response headers/bytes have already been sent to client."""


@dataclass
class BridgeConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8096
    allow_remote: bool = False
    upstream_host: str = "127.0.0.1"
    upstream_port: int = 8000
    enable_thinking: str = "passthrough"
    min_output_tokens: int = 0
    max_output_tokens: int = 0
    default_sampling: dict[str, Any] = field(default_factory=dict)
    model_aliases: dict[str, str] = field(default_factory=dict)
    max_body_bytes: int = 32 * 1024 * 1024
    connect_timeout_s: float = 10.0
    idle_timeout_s: float = 900.0
    slots_max_active: float = 0.0
    quiet: bool = False

    def __post_init__(self) -> None:
        self.listen_host = normalize_socket_host(self.listen_host)
        self.upstream_host = normalize_socket_host(self.upstream_host)


def normalize_socket_host(host: str) -> str:
    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        return cleaned[1:-1].strip()
    return cleaned


def format_host_header(host: str, port: int) -> str:
    clean = normalize_socket_host(host)
    if ":" in clean:
        return f"[{clean}]:{port}"
    return f"{clean}:{port}"


def is_loopback_host(host: str) -> bool:
    cleaned = normalize_socket_host(host)
    if cleaned.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _parse_int_env(env: Mapping[str, str], key: str, default: int, minimum: int = 0) -> int:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        val = int(raw, 10)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc
    if val < minimum:
        raise ConfigError(f"{key} must be >= {minimum}, got {val}")
    return val


def _parse_float_env(env: Mapping[str, str], key: str, default: float, minimum: float = 0.0) -> float:
    raw = env.get(key, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number, got {raw!r}") from exc
    if math.isnan(val) or math.isinf(val) or val < minimum:
        raise ConfigError(f"{key} must be a finite number >= {minimum}, got {raw!r}")
    return val


def load_config_from_env(
    env: Mapping[str, str] | None = None,
    cli_args: list[str] | None = None,
) -> BridgeConfig:
    source = os.environ if env is None else env

    parser = argparse.ArgumentParser(
        prog="vllm-bridge",
        description="HTTP/1.1 canonical-header and model-alias proxy for local vLLM / llama-proxy.",
    )
    parser.add_argument("--host", default=source.get("VLLM_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=_parse_int_env(source, "VLLM_BRIDGE_PORT", 8096, 1))
    parser.add_argument("--upstream-host", default=source.get("VLLM_UPSTREAM_HOST", "127.0.0.1").strip() or "127.0.0.1")
    parser.add_argument("--upstream-port", type=int, default=_parse_int_env(source, "VLLM_UPSTREAM_PORT", 8000, 1))
    parser.add_argument("--allow-remote", action="store_true", default=source.get("VLLM_BRIDGE_ALLOW_REMOTE", "").strip() == "1")
    parser.add_argument("--quiet", action="store_true", default=source.get("VLLM_BRIDGE_QUIET", "").strip() == "1")

    parsed = parser.parse_args(cli_args if cli_args is not None else [])

    if not (1 <= parsed.port <= 65535):
        raise ConfigError(f"Listen port out of range (1..65535): {parsed.port}")
    if not (1 <= parsed.upstream_port <= 65535):
        raise ConfigError(f"Upstream port out of range (1..65535): {parsed.upstream_port}")

    if not is_loopback_host(parsed.host) and not parsed.allow_remote:
        raise ConfigError(
            f"Refusing to bind vllm-bridge to non-loopback address {parsed.host!r} without authentication. "
            "Bind to 127.0.0.1 / ::1 / localhost or set VLLM_BRIDGE_ALLOW_REMOTE=1 behind a trusted firewall."
        )

    thinking = (source.get("VLLM_ENABLE_THINKING", "passthrough").strip() or "passthrough").lower()
    if thinking not in {"passthrough", "true", "false"}:
        raise ConfigError(f"VLLM_ENABLE_THINKING must be 'passthrough', 'true', or 'false', got {thinking!r}")

    min_tok = _parse_int_env(source, "VLLM_MIN_OUTPUT_TOKENS", 0, 0)
    max_tok = _parse_int_env(source, "VLLM_MAX_OUTPUT_TOKENS", 0, 0)
    if min_tok > 0 and max_tok > 0 and min_tok > max_tok:
        raise ConfigError(f"VLLM_MIN_OUTPUT_TOKENS ({min_tok}) cannot exceed VLLM_MAX_OUTPUT_TOKENS ({max_tok})")

    sampling_raw = source.get("VLLM_DEFAULT_SAMPLING_JSON", "").strip()
    default_sampling: dict[str, Any] = {}
    if sampling_raw:
        try:
            loaded_sampling = json.loads(sampling_raw)
        except ValueError as exc:
            raise ConfigError(f"VLLM_DEFAULT_SAMPLING_JSON is not valid JSON: {exc}") from exc
        if not isinstance(loaded_sampling, dict):
            raise ConfigError("VLLM_DEFAULT_SAMPLING_JSON must decode to a JSON object")
        default_sampling = loaded_sampling

    aliases_raw = source.get("VLLM_MODEL_ALIASES_JSON", "{}").strip() or "{}"
    try:
        loaded_aliases = json.loads(aliases_raw)
    except ValueError as exc:
        raise ConfigError(f"VLLM_MODEL_ALIASES_JSON is not valid JSON: {exc}") from exc
    if not isinstance(loaded_aliases, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in loaded_aliases.items()
    ):
        raise ConfigError("VLLM_MODEL_ALIASES_JSON must decode to a JSON object mapping string aliases to model IDs")

    max_body = _parse_int_env(source, "VLLM_MAX_BODY_BYTES", 32 * 1024 * 1024, 1)
    connect_timeout = _parse_float_env(source, "VLLM_CONNECT_TIMEOUT_S", 10.0, 0.05)
    idle_timeout = _parse_float_env(source, "VLLM_IDLE_TIMEOUT_S", 900.0, 1.0)
    slots_max_active = _parse_float_env(source, "VLLM_SLOTS_MAX_ACTIVE", 0.0, 0.0)

    return BridgeConfig(
        listen_host=normalize_socket_host(parsed.host),
        listen_port=parsed.port,
        allow_remote=parsed.allow_remote,
        upstream_host=normalize_socket_host(parsed.upstream_host),
        upstream_port=parsed.upstream_port,
        enable_thinking=thinking,
        min_output_tokens=min_tok,
        max_output_tokens=max_tok,
        default_sampling=default_sampling,
        model_aliases=dict(loaded_aliases),
        max_body_bytes=max_body,
        connect_timeout_s=connect_timeout,
        idle_timeout_s=idle_timeout,
        slots_max_active=slots_max_active,
        quiet=parsed.quiet,
    )


def canonical_header_name(name: bytes) -> bytes:
    return b"-".join(part[:1].upper() + part[1:].lower() for part in name.split(b"-"))


def _clamp_token_fields(payload: dict[str, Any], min_tokens: int, max_tokens: int) -> bool:
    if min_tokens <= 0 and max_tokens <= 0:
        return False
    changed = False
    for key in ("max_tokens", "max_completion_tokens"):
        value = payload.get(key)
        if value is None or isinstance(value, bool):
            continue
        parsed: int | None = None
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, float):
            if value.is_integer():
                parsed = int(value)
        elif isinstance(value, str):
            text = value.strip()
            if text.lstrip("+-").isdigit() and re.fullmatch(r"[+-]?[0-9]+", text):
                parsed = int(text, 10)
        if parsed is None:
            continue
        if max_tokens > 0 and parsed > max_tokens:
            payload[key] = max_tokens
            changed = True
        elif min_tokens > 0 and 0 < parsed < min_tokens:
            payload[key] = min_tokens
            changed = True
    return changed


def rewrite_request_body(body: bytes, cfg: BridgeConfig) -> bytes:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body
    if not isinstance(payload, dict):
        return body

    changed = False
    model = payload.get("model")
    if isinstance(model, str) and model in cfg.model_aliases:
        payload["model"] = cfg.model_aliases[model]
        changed = True

    if "messages" in payload:
        if cfg.enable_thinking in {"true", "false"}:
            desired_bool = cfg.enable_thinking == "true"
            kwargs = payload.get("chat_template_kwargs")
            if kwargs is None:
                payload["chat_template_kwargs"] = {"enable_thinking": desired_bool}
                changed = True
            elif isinstance(kwargs, dict) and "enable_thinking" not in kwargs:
                kwargs["enable_thinking"] = desired_bool
                changed = True

        if cfg.default_sampling and payload.get("temperature") is None:
            for s_key, s_val in cfg.default_sampling.items():
                if payload.get(s_key) is None:
                    payload[s_key] = s_val
                    changed = True

        if _clamp_token_fields(payload, cfg.min_output_tokens, cfg.max_output_tokens):
            changed = True

    if not changed:
        return body
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@dataclass
class ParsedHttpRequest:
    method: bytes
    target: bytes
    version: bytes
    headers: list[tuple[bytes, bytes]]
    body: bytes
    content_type: bytes
    authorization: bytes
    had_body_framing: bool
    wants_close: bool


async def _read_bounded_line(reader: asyncio.StreamReader, max_len: int) -> bytes:
    try:
        line = await reader.readline()
    except asyncio.LimitOverrunError as exc:
        raise BadHttpRequest("HTTP line exceeded buffer limit") from exc
    if len(line) > max_len:
        raise BadHttpRequest("HTTP header line too long")
    return line


async def read_chunked_stream(reader: asyncio.StreamReader, max_bytes: int) -> bytes:
    parts: list[bytes] = []
    total = 0
    while True:
        line = await _read_bounded_line(reader, 4096)
        if not line.endswith(b"\r\n"):
            raise BadHttpRequest("Malformed chunk size line")
        size_token = line[:-2].split(b";", 1)[0].strip()
        if not size_token or not HEX_DIGITS_RE.fullmatch(size_token):
            raise BadHttpRequest("Invalid hexadecimal chunk size")
        size = int(size_token, 16)
        if size == 0:
            trailer_bytes = 0
            while True:
                t_line = await _read_bounded_line(reader, 8192)
                if not t_line.endswith(b"\r\n"):
                    raise BadHttpRequest("Malformed chunk trailer")
                if t_line == b"\r\n":
                    break
                trailer_bytes += len(t_line)
                if trailer_bytes > MAX_TRAILER_BYTES:
                    raise BadHttpRequest("Chunk trailers too large")
            break
        total += size
        if total > max_bytes:
            raise PayloadTooLargeError("Chunked request body exceeded limit")
        try:
            chunk_and_crlf = await reader.readexactly(size + 2)
        except asyncio.IncompleteReadError as exc:
            raise BadHttpRequest("Truncated chunk payload") from exc
        if not chunk_and_crlf.endswith(b"\r\n"):
            raise BadHttpRequest("Missing CRLF after chunk payload")
        parts.append(chunk_and_crlf[:-2])
    return b"".join(parts)


async def read_client_request(reader: asyncio.StreamReader, cfg: BridgeConfig) -> ParsedHttpRequest | None:
    first_line = await asyncio.wait_for(_read_bounded_line(reader, MAX_HEADER_BYTES), timeout=cfg.idle_timeout_s)
    if first_line == b"":
        return None
    if not first_line.endswith(b"\r\n"):
        raise BadHttpRequest("Malformed request start line")

    total_header_bytes = len(first_line)
    start_raw = first_line[:-2]
    parts = start_raw.split(b" ")
    if len(parts) != 3:
        raise BadHttpRequest("Invalid HTTP request start line")
    method, target, version = parts
    if not METHOD_RE.fullmatch(method):
        raise BadHttpRequest("Invalid HTTP method")
    if not target or not (target.startswith(b"/") or (method == b"OPTIONS" and target == b"*")):
        raise BadHttpRequest("Invalid request target")
    if any(ch < 0x21 or ch == 0x7F for ch in target):
        raise BadHttpRequest("Control character in request target")
    if version not in {b"HTTP/1.1", b"HTTP/1.0"}:
        raise BadHttpRequest("Unsupported HTTP version")

    headers: list[tuple[bytes, bytes]] = []
    cl_values: list[bytes] = []
    te_values: list[bytes] = []
    conn_tokens: set[bytes] = set()
    content_type = b""
    authorization = b""

    while True:
        hline = await asyncio.wait_for(_read_bounded_line(reader, MAX_HEADER_BYTES), timeout=cfg.idle_timeout_s)
        if not hline.endswith(b"\r\n"):
            raise BadHttpRequest("Truncated HTTP header block")
        total_header_bytes += len(hline)
        if total_header_bytes > MAX_HEADER_BYTES:
            raise BadHttpRequest("HTTP headers exceed maximum size")
        if hline == b"\r\n":
            break
        if len(headers) >= MAX_HEADER_COUNT:
            raise BadHttpRequest("Too many HTTP headers")

        raw_field = hline[:-2]
        name, sep, raw_val = raw_field.partition(b":")
        if not sep or not name or not HEADER_TOKEN_RE.fullmatch(name):
            raise BadHttpRequest("Malformed HTTP header name")
        val = raw_val.strip(b" \t")
        if b"\r" in val or b"\n" in val or b"\x00" in val:
            raise BadHttpRequest("Invalid control byte in header value")

        low_name = name.lower()
        if low_name == b"content-length":
            cl_values.append(val)
        elif low_name == b"transfer-encoding":
            te_values.append(val)
        elif low_name == b"connection":
            for tok in val.lower().split(b","):
                cleaned_tok = tok.strip()
                if cleaned_tok:
                    conn_tokens.add(cleaned_tok)
        elif low_name == b"content-type":
            content_type = val
        elif low_name == b"authorization":
            authorization = val

        headers.append((name, val))

    if cl_values and te_values:
        raise BadHttpRequest("Simultaneous Content-Length and Transfer-Encoding rejected")
    if len(cl_values) > 1:
        raise BadHttpRequest("Duplicate Content-Length rejected")
    if len(te_values) > 1:
        raise BadHttpRequest("Duplicate Transfer-Encoding rejected")

    content_length = 0
    is_chunked = False
    had_body_framing = False

    if cl_values:
        if not ASCII_DIGITS_RE.fullmatch(cl_values[0]):
            raise BadHttpRequest("Invalid Content-Length value")
        content_length = int(cl_values[0], 10)
        if content_length > cfg.max_body_bytes:
            raise PayloadTooLargeError("Content-Length exceeds VLLM_MAX_BODY_BYTES")
        had_body_framing = True
    elif te_values:
        if te_values[0].lower() != b"chunked":
            raise BadHttpRequest("Unsupported Transfer-Encoding")
        is_chunked = True
        had_body_framing = True

    if is_chunked:
        body = await asyncio.wait_for(read_chunked_stream(reader, cfg.max_body_bytes), timeout=cfg.idle_timeout_s)
    elif content_length > 0:
        try:
            body = await asyncio.wait_for(reader.readexactly(content_length), timeout=cfg.idle_timeout_s)
        except asyncio.IncompleteReadError as exc:
            raise BadHttpRequest("Incomplete request body") from exc
    else:
        body = b""

    wants_close = b"close" in conn_tokens or (version == b"HTTP/1.0" and b"keep-alive" not in conn_tokens)
    return ParsedHttpRequest(
        method=method,
        target=target,
        version=version,
        headers=headers,
        body=body,
        content_type=content_type,
        authorization=authorization,
        had_body_framing=had_body_framing,
        wants_close=wants_close,
    )


def format_json_http_response(
    status_code: int,
    reason: str,
    payload_obj: Any,
    close: bool = True,
    head_only: bool = False,
) -> bytes:
    payload = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    conn_val = b"close" if close else b"keep-alive"
    head = (
        f"HTTP/1.1 {status_code} {reason}\r\n".encode("ascii")
        + b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(payload)}\r\n".encode("ascii")
        + b"Connection: "
        + conn_val
        + b"\r\n\r\n"
    )
    return head if head_only else (head + payload)


def parse_prometheus_sample(line: str, metric_names: tuple[str, ...]) -> float | None:
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None

    matched_name = ""
    for name in metric_names:
        if stripped.startswith(name):
            boundary = stripped[len(name) : len(name) + 1]
            if boundary in {" ", "\t", "{"}:
                matched_name = name
                break
    if not matched_name:
        return None

    idx = len(matched_name)
    if idx < len(stripped) and stripped[idx] == "{":
        idx += 1
        in_quotes = False
        escaped = False
        closed = False
        while idx < len(stripped):
            ch = stripped[idx]
            idx += 1
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_quotes:
                escaped = True
                continue
            if ch == '"':
                in_quotes = not in_quotes
                continue
            if ch == "}" and not in_quotes:
                closed = True
                break
        if not closed:
            raise ValueError("Unclosed Prometheus label block")

    remainder = stripped[idx:]
    if not remainder or remainder[0] not in {" ", "\t"}:
        raise ValueError("Missing whitespace before Prometheus metric value")
    tokens = remainder.strip().split()
    if not tokens:
        raise ValueError("Missing Prometheus metric value")
    val = float(tokens[0])
    if math.isnan(val) or math.isinf(val):
        raise ValueError("Non-finite Prometheus metric value")
    return val


async def _read_upstream_response_headers(reader: asyncio.StreamReader, timeout_s: float) -> tuple[int, list[bytes], dict[bytes, bytes]]:
    status_line = await asyncio.wait_for(_read_bounded_line(reader, MAX_HEADER_BYTES), timeout=timeout_s)
    if not status_line or not status_line.endswith(b"\r\n"):
        raise ConnectionError("Empty or truncated upstream status line")
    parts = status_line[:-2].split(b" ", 2)
    if len(parts) < 2 or not ASCII_DIGITS_RE.fullmatch(parts[1]):
        raise ConnectionError("Malformed upstream status line")
    status_code = int(parts[1], 10)

    raw_lines = [status_line[:-2]]
    meta: dict[bytes, bytes] = {}
    total = len(status_line)
    while True:
        hline = await asyncio.wait_for(_read_bounded_line(reader, MAX_HEADER_BYTES), timeout=timeout_s)
        if not hline.endswith(b"\r\n"):
            raise ConnectionError("Truncated upstream response headers")
        total += len(hline)
        if total > MAX_HEADER_BYTES:
            raise ConnectionError("Upstream headers too large")
        if hline == b"\r\n":
            break
        raw_lines.append(hline[:-2])
        name, sep, val = hline[:-2].partition(b":")
        if sep:
            low = name.strip().lower()
            if low in meta and low == b"connection":
                meta[low] = meta[low] + b", " + val.strip()
            else:
                meta[low] = val.strip()
    return status_code, raw_lines, meta


async def query_slots_response(
    cfg: BridgeConfig,
    authorization: bytes,
    close: bool,
    head_only: bool = False,
) -> bytes:
    known = False
    busy = True
    writer: asyncio.StreamWriter | None = None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(normalize_socket_host(cfg.upstream_host), cfg.upstream_port, limit=131072),
            timeout=cfg.connect_timeout_s,
        )
        req_lines = [
            b"GET /metrics HTTP/1.1",
            f"Host: {format_host_header(cfg.upstream_host, cfg.upstream_port)}".encode("ascii"),
            b"Connection: close",
        ]
        if authorization:
            req_lines.append(b"Authorization: " + authorization)
        writer.write(b"\r\n".join(req_lines) + b"\r\n\r\n")
        await writer.drain()

        metrics_timeout = max(cfg.connect_timeout_s, 10.0)
        status_code, _lines, meta = await _read_upstream_response_headers(reader, metrics_timeout)
        if status_code == 200:
            te = meta.get(b"transfer-encoding", b"").lower()
            if te == b"chunked":
                raw_metrics = await asyncio.wait_for(
                    read_chunked_stream(reader, MAX_METRICS_BYTES),
                    timeout=metrics_timeout,
                )
            elif b"content-length" in meta:
                cl_raw = meta[b"content-length"]
                if not ASCII_DIGITS_RE.fullmatch(cl_raw):
                    raise ValueError("Invalid /metrics Content-Length")
                cl = int(cl_raw, 10)
                if cl > MAX_METRICS_BYTES:
                    raise PayloadTooLargeError("/metrics exceeds 4 MiB ceiling")
                raw_metrics = await asyncio.wait_for(reader.readexactly(cl), timeout=metrics_timeout)
            else:
                chunks: list[bytes] = []
                read_total = 0
                while True:
                    piece = await asyncio.wait_for(reader.read(65536), timeout=metrics_timeout)
                    if not piece:
                        break
                    read_total += len(piece)
                    if read_total > MAX_METRICS_BYTES:
                        raise PayloadTooLargeError("/metrics stream exceeds 4 MiB ceiling")
                    chunks.append(piece)
                raw_metrics = b"".join(chunks)

            active = 0.0
            target_metrics = ("vllm:num_requests_running", "vllm:num_requests_waiting")
            for line in raw_metrics.decode("utf-8", "replace").splitlines():
                sample = parse_prometheus_sample(line, target_metrics)
                if sample is not None:
                    active += sample
                    known = True
            busy = active > cfg.slots_max_active
    except (OSError, ValueError, asyncio.TimeoutError, BadHttpRequest, PayloadTooLargeError):
        known = False
        busy = True
    finally:
        if writer is not None:
            writer.close()

    if not known or busy:
        return format_json_http_response(
            503,
            "Service Unavailable",
            {"error": {"message": "no slot available", "code": 503}},
            close=close,
            head_only=head_only,
        )
    return format_json_http_response(
        200,
        "OK",
        [{"id": 0, "is_processing": False, "state": 0}],
        close=close,
        head_only=head_only,
    )


async def probe_upstream_error_response(
    connect_fn: Callable[..., Any],
    host: str,
    port: int,
    timeout_s: float,
) -> tuple[int, bytes]:
    try:
        conn = await asyncio.wait_for(connect_fn(normalize_socket_host(host), port), timeout=timeout_s)
        if isinstance(conn, tuple) and len(conn) == 2 and hasattr(conn[1], "close"):
            conn[1].close()
        return 200, b""
    except asyncio.TimeoutError:
        return 504, format_json_http_response(
            504,
            "Gateway Timeout",
            {"error": {"message": "upstream connection timed out", "code": 504}},
            close=True,
        )
    except OSError:
        return 502, format_json_http_response(
            502,
            "Bad Gateway",
            {"error": {"message": "upstream unavailable", "code": 502}},
            close=True,
        )


def build_upstream_request_bytes(req: ParsedHttpRequest, body: bytes, cfg: BridgeConfig) -> bytes:
    start_line = req.method + b" " + req.target + b" HTTP/1.1"
    out_headers: list[bytes] = [f"Host: {format_host_header(cfg.upstream_host, cfg.upstream_port)}".encode("ascii")]

    for raw_name, raw_val in req.headers:
        low = raw_name.lower()
        if low in {b"host", b"content-length"} or low in HOP_BY_HOP_HEADERS:
            continue
        out_headers.append(canonical_header_name(raw_name) + b": " + raw_val)

    if len(body) > 0 or req.had_body_framing or req.method in {b"POST", b"PUT", b"PATCH"}:
        out_headers.append(f"Content-Length: {len(body)}".encode("ascii"))

    out_headers.append(b"Connection: close" if req.wants_close else b"Connection: keep-alive")
    return start_line + b"\r\n" + b"\r\n".join(out_headers) + b"\r\n\r\n" + body


async def relay_upstream_response(
    req: ParsedHttpRequest,
    up_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    cfg: BridgeConfig,
) -> tuple[bool, bool]:
    """Reads exactly one HTTP response from upstream and streams it to client.

    Returns `(upstream_can_reuse, client_must_close)`.
    Raises `UpstreamMidStreamError` if upstream fails after bytes were already written to `client_writer`.
    """
    started_client_write = False
    try:
        while True:
            status_code, raw_lines, meta = await _read_upstream_response_headers(up_reader, cfg.idle_timeout_s)
            is_interim_1xx = 100 <= status_code < 200 and status_code != 101
            te = meta.get(b"transfer-encoding", b"").lower()
            if not is_interim_1xx and b"chunked" not in te and b"content-length" in meta:
                if not ASCII_DIGITS_RE.fullmatch(meta[b"content-length"]):
                    raise ValueError("Invalid upstream Content-Length")

            started_client_write = True
            client_writer.write(b"\r\n".join(raw_lines) + b"\r\n\r\n")
            await client_writer.drain()
            if is_interim_1xx:
                continue
            break

        up_conn_tokens = {tok.strip() for tok in meta.get(b"connection", b"").lower().split(b",") if tok.strip()}
        up_version_is_10 = raw_lines[0].startswith(b"HTTP/1.0")
        upstream_can_reuse = (b"close" not in up_conn_tokens) and not (
            up_version_is_10 and b"keep-alive" not in up_conn_tokens
        )

        if req.method == b"HEAD" or status_code in {204, 304}:
            return upstream_can_reuse, req.wants_close

        if b"chunked" in te:
            while True:
                size_line = await asyncio.wait_for(_read_bounded_line(up_reader, 8192), timeout=cfg.idle_timeout_s)
                if not size_line or not size_line.endswith(b"\r\n"):
                    raise ConnectionError("Unexpected EOF during upstream chunked response")
                size_tok = size_line[:-2].split(b";", 1)[0].strip()
                if not size_tok or not HEX_DIGITS_RE.fullmatch(size_tok):
                    raise ValueError("Invalid upstream chunk size")
                client_writer.write(size_line)
                chunk_size = int(size_tok, 16)
                if chunk_size == 0:
                    while True:
                        t_line = await asyncio.wait_for(_read_bounded_line(up_reader, 8192), timeout=cfg.idle_timeout_s)
                        if not t_line or not t_line.endswith(b"\r\n"):
                            raise ConnectionError("Truncated upstream chunk trailers")
                        client_writer.write(t_line)
                        if t_line == b"\r\n":
                            break
                    await client_writer.drain()
                    break
                remaining = chunk_size + 2
                while remaining > 0:
                    piece = await asyncio.wait_for(
                        up_reader.read(min(65536, remaining)),
                        timeout=cfg.idle_timeout_s,
                    )
                    if not piece:
                        raise ConnectionError("Truncated chunk data from upstream")
                    remaining -= len(piece)
                    client_writer.write(piece)
                await client_writer.drain()
            return upstream_can_reuse, req.wants_close

        if b"content-length" in meta:
            remaining = int(meta[b"content-length"], 10)
            while remaining > 0:
                piece = await asyncio.wait_for(up_reader.read(min(65536, remaining)), timeout=cfg.idle_timeout_s)
                if not piece:
                    raise ConnectionError("Truncated Content-Length body from upstream")
                remaining -= len(piece)
                client_writer.write(piece)
                await client_writer.drain()
            return upstream_can_reuse, req.wants_close

        # Unbounded stream until upstream EOF (e.g., HTTP/1.0 or Connection: close SSE)
        while True:
            piece = await asyncio.wait_for(up_reader.read(65536), timeout=cfg.idle_timeout_s)
            if not piece:
                break
            client_writer.write(piece)
            await client_writer.drain()
        return False, True
    except UpstreamMidStreamError:
        raise
    except (ConnectionError, OSError, ValueError, asyncio.TimeoutError) as exc:
        if started_client_write:
            raise UpstreamMidStreamError(str(exc)) from exc
        raise


async def handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    cfg: BridgeConfig,
) -> None:
    up_reader: asyncio.StreamReader | None = None
    up_writer: asyncio.StreamWriter | None = None

    def close_upstream() -> None:
        nonlocal up_reader, up_writer
        if up_writer is not None:
            up_writer.close()
        up_reader = None
        up_writer = None

    try:
        while True:
            try:
                req = await read_client_request(client_reader, cfg)
            except BadHttpRequest as exc:
                client_writer.write(
                    format_json_http_response(400, "Bad Request", {"error": {"message": str(exc), "code": 400}}, close=True)
                )
                await client_writer.drain()
                break
            except PayloadTooLargeError:
                client_writer.write(
                    format_json_http_response(
                        413,
                        "Payload Too Large",
                        {"error": {"message": "request body too large", "code": 413}},
                        close=True,
                    )
                )
                await client_writer.drain()
                break
            except asyncio.TimeoutError:
                break

            if req is None:
                break

            path_only = req.target.split(b"?", 1)[0]
            if path_only == b"/slots":
                if req.method not in {b"GET", b"HEAD"}:
                    client_writer.write(
                        format_json_http_response(
                            405,
                            "Method Not Allowed",
                            {"error": {"message": "GET required for /slots", "code": 405}},
                            close=req.wants_close,
                        )
                    )
                else:
                    slots_resp = await query_slots_response(
                        cfg,
                        req.authorization,
                        close=req.wants_close,
                        head_only=(req.method == b"HEAD"),
                    )
                    client_writer.write(slots_resp)
                await client_writer.drain()
                if req.wants_close:
                    break
                continue

            body = req.body
            if body and b"json" in req.content_type.lower():
                body = rewrite_request_body(body, cfg)

            outbound_bytes = build_upstream_request_bytes(req, body, cfg)

            sent_and_relayed = False
            for attempt in range(2):
                if up_writer is not None and (up_writer.is_closing() or up_reader is None or up_reader.at_eof()):
                    close_upstream()
                reused_existing = up_writer is not None
                if up_writer is None or up_reader is None:
                    try:
                        up_reader, up_writer = await asyncio.wait_for(
                            asyncio.open_connection(
                                normalize_socket_host(cfg.upstream_host),
                                cfg.upstream_port,
                                limit=131072,
                            ),
                            timeout=cfg.connect_timeout_s,
                        )
                    except asyncio.TimeoutError:
                        client_writer.write(
                            format_json_http_response(
                                504,
                                "Gateway Timeout",
                                {"error": {"message": "upstream connection timed out", "code": 504}},
                                close=True,
                            )
                        )
                        await client_writer.drain()
                        return
                    except OSError:
                        client_writer.write(
                            format_json_http_response(
                                502,
                                "Bad Gateway",
                                {"error": {"message": "upstream unavailable", "code": 502}},
                                close=True,
                            )
                        )
                        await client_writer.drain()
                        return

                try:
                    up_writer.write(outbound_bytes)
                    await up_writer.drain()
                    can_reuse, must_close_client = await relay_upstream_response(
                        req, up_reader, client_writer, cfg
                    )
                    if not can_reuse:
                        close_upstream()
                    sent_and_relayed = True
                    if must_close_client:
                        return
                    break
                except UpstreamMidStreamError:
                    close_upstream()
                    return
                except (ConnectionError, OSError, ValueError) as exc:
                    close_upstream()
                    if reused_existing and attempt == 0 and req.method in RETRYABLE_IDEMPOTENT_METHODS:
                        continue
                    client_writer.write(
                        format_json_http_response(
                            502,
                            "Bad Gateway",
                            {"error": {"message": f"upstream error: {type(exc).__name__}", "code": 502}},
                            close=True,
                        )
                    )
                    await client_writer.drain()
                    return
                except asyncio.TimeoutError:
                    close_upstream()
                    client_writer.write(
                        format_json_http_response(
                            504,
                            "Gateway Timeout",
                            {"error": {"message": "upstream response timed out", "code": 504}},
                            close=True,
                        )
                    )
                    await client_writer.drain()
                    return

            if not sent_and_relayed:
                break
    except (ConnectionResetError, BrokenPipeError):
        return
    finally:
        close_upstream()
        client_writer.close()


async def serve_bridge(cfg: BridgeConfig) -> None:
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, cfg),
        normalize_socket_host(cfg.listen_host),
        cfg.listen_port,
        limit=131072,
    )
    if not cfg.quiet:
        print(
            f"[vllm-bridge] listening on {format_host_header(cfg.listen_host, cfg.listen_port)} -> "
            f"{format_host_header(cfg.upstream_host, cfg.upstream_port)} (thinking={cfg.enable_thinking})",
            flush=True,
        )
    async with server:
        await server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    try:
        cfg = load_config_from_env(os.environ, argv if argv is not None else sys.argv[1:])
    except ConfigError as exc:
        print(f"[vllm-bridge] configuration error: {exc}", file=sys.stderr, flush=True)
        return EX_CONFIG

    try:
        asyncio.run(serve_bridge(cfg))
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"[vllm-bridge] bind/runtime error: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
