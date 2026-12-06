#!/usr/bin/env python3
"""Transparent Anthropic proxy wrapper for `ai claude` against local llama-server.

Claude Code (v2.1+) injects hook outputs (e.g. SessionStart:startup) as
`"role": "system"` items inside `messages[]`, which triggers HTTP 500
("System message must be at the beginning.") in strict Jinja chat templates
like Qwen 3.5. This launcher hosts an ephemeral localhost proxy that moves any
in-messages system entries into the top-level `system` block before forwarding
requests to llama-server.
"""

from __future__ import annotations

import http.client
import http.server
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import urllib.parse
from typing import Any

SSE_FIRST_HEADER_GRACE_S = 2.0
SSE_KEEPALIVE_INTERVAL_S = 8.0


def _to_system_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    if isinstance(content, list):
        blocks: list[dict[str, Any]] = []
        for item in content:
            if isinstance(item, dict):
                blocks.append(item)
            elif isinstance(item, str) and item:
                blocks.append({"type": "text", "text": item})
        return blocks
    return []


def _is_compaction_request(data: dict[str, Any]) -> bool:
    """Detect Claude Code conversation summarization / auto-compact calls."""
    if data.get("tools"):
        return False
    chunks: list[str] = []
    sys_val = data.get("system")
    if isinstance(sys_val, str):
        chunks.append(sys_val)
    elif isinstance(sys_val, list):
        for item in sys_val:
            if isinstance(item, dict) and item.get("text"):
                chunks.append(str(item["text"]))
    for m in data.get("messages") or []:
        if isinstance(m, dict):
            c = m.get("content")
            if isinstance(c, str):
                chunks.append(c[-1500:])
            elif isinstance(c, list):
                for b in c:
                    if isinstance(b, dict) and b.get("text"):
                        chunks.append(str(b["text"])[-1500:])
    joined = "\n".join(chunks).lower()
    markers = (
        "create a detailed summary",
        "summarize the recent portion",
        "summarization",
        "<summary>",
        "ran out of context",
    )
    return any(tok in joined for tok in markers)


def prepare_anthropic_payload(body: bytes) -> tuple[bytes, bool]:
    """Sanitize in-messages system blocks, fix compaction thinking, and detect SSE streaming."""
    try:
        data = json.loads(body)
    except Exception:
        return body, False

    if not isinstance(data, dict):
        return body, False

    is_stream = bool(data.get("stream") is True)
    modified = False

    messages = data.get("messages")
    if isinstance(messages, list) and any(isinstance(m, dict) and m.get("role") == "system" for m in messages):
        sys_blocks = _to_system_blocks(data.get("system"))
        filtered_messages: list[Any] = []
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "system":
                sys_blocks.extend(_to_system_blocks(msg.get("content")))
            else:
                filtered_messages.append(msg)
        if sys_blocks:
            data["system"] = sys_blocks
        data["messages"] = filtered_messages
        modified = True

    if _is_compaction_request(data):
        # Evita que llama-server gaste todos los tokens en <think> dejando el resumen vacío
        data["thinking"] = {"type": "disabled"}
        try:
            cur_max = int(data.get("max_tokens") or 0)
        except Exception:
            cur_max = 0
        if cur_max < 2048:
            data["max_tokens"] = 2048
        modified = True

    if not modified:
        return body, is_stream
    return json.dumps(data, ensure_ascii=False).encode("utf-8"), is_stream


def sanitize_anthropic_payload(body: bytes) -> bytes:
    """Move any `role == 'system'` entries in `messages` into top-level `system`."""
    sanitized, _ = prepare_anthropic_payload(body)
    return sanitized


def _format_sse_error(message: str) -> bytes:
    payload = json.dumps(
        {"type": "error", "error": {"type": "api_error", "message": message}},
        ensure_ascii=False,
    )
    return f"event: error\ndata: {payload}\n\n".encode("utf-8")


def _make_handler(
    upstream_host: str,
    upstream_port: int,
    first_header_grace_s: float = SSE_FIRST_HEADER_GRACE_S,
    keepalive_interval_s: float = SSE_KEEPALIVE_INTERVAL_S,
) -> type[http.server.BaseHTTPRequestHandler]:
    class AnthropicSanitizerHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def setup(self) -> None:
            super().setup()
            try:
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except Exception:
                pass

        def _send_sse_headers(self) -> None:
            self.send_response(200, "OK")
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

        def _forward_streaming(self, method: str, headers: dict[str, str], body: bytes) -> None:
            ev_q: queue.Queue[tuple[Any, ...]] = queue.Queue()
            stop_evt = threading.Event()
            conn_holder: list[http.client.HTTPConnection] = []

            def _worker() -> None:
                # timeout=None: espera ilimitada para prefills / thinking largos en local
                conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=None)
                conn_holder.append(conn)
                pending = bytearray()
                try:
                    conn.request(method, self.path, body=body if body else None, headers=headers)
                    resp = conn.getresponse()
                    ev_q.put(("headers", resp.status, resp.reason, resp.getheaders()))
                    if resp.status >= 400:
                        while not stop_evt.is_set():
                            chunk = resp.read1(4096)
                            if not chunk:
                                break
                            ev_q.put(("chunk", chunk))
                        ev_q.put(("eof",))
                        return

                    while not stop_evt.is_set():
                        chunk = resp.read1(4096)
                        if not chunk:
                            break
                        pending.extend(chunk)
                        # Emitir solo hasta un límite completo de evento SSE (\n\n o \r\n\r\n) o fin de línea
                        boundary = max(pending.rfind(b"\n\n"), pending.rfind(b"\r\n\r\n"))
                        if boundary != -1:
                            cut = boundary + (4 if pending[boundary:boundary + 4] == b"\r\n\r\n" else 2)
                            ev_q.put(("chunk", bytes(pending[:cut]), True))
                            del pending[:cut]
                        elif b"\n" in pending and len(pending) > 8192:
                            cut = pending.rfind(b"\n") + 1
                            ev_q.put(("chunk", bytes(pending[:cut]), False))
                            del pending[:cut]
                    if pending:
                        ev_q.put(("chunk", bytes(pending), True))
                    ev_q.put(("eof",))
                except Exception as exc:
                    if not stop_evt.is_set():
                        ev_q.put(("error", exc))
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass

            worker = threading.Thread(target=_worker, daemon=True)
            worker.start()

            headers_sent = False
            upstream_error_status: int | None = None
            err_buf = bytearray()
            at_event_boundary = True
            wait_s = first_header_grace_s

            try:
                while True:
                    try:
                        item = ev_q.get(timeout=wait_s)
                    except queue.Empty:
                        if not headers_sent:
                            self._send_sse_headers()
                            headers_sent = True
                            at_event_boundary = True
                        wait_s = keepalive_interval_s
                        if at_event_boundary:
                            self.wfile.write(b": keep-alive\n\n")
                            self.wfile.flush()
                        continue

                    kind = item[0]
                    if kind == "headers":
                        _, status, reason, resp_headers = item
                        wait_s = keepalive_interval_s
                        if not headers_sent:
                            self.send_response(status, reason)
                            for key, val in resp_headers:
                                low = key.lower()
                                if low in ("transfer-encoding", "content-length", "connection"):
                                    continue
                                self.send_header(key, val)
                            self.send_header("Connection", "close")
                            self.end_headers()
                            headers_sent = True
                        elif status >= 400:
                            upstream_error_status = status
                    elif kind == "chunk":
                        chunk = item[1]
                        is_boundary = item[2] if len(item) > 2 else True
                        if upstream_error_status is not None:
                            err_buf.extend(chunk[:4096])
                        else:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            at_event_boundary = bool(is_boundary)
                    elif kind == "eof":
                        if upstream_error_status is not None:
                            detail = err_buf.decode("utf-8", errors="replace").strip()
                            self.wfile.write(
                                _format_sse_error(f"Upstream HTTP {upstream_error_status}: {detail[:500]}")
                            )
                            self.wfile.flush()
                        break
                    elif kind == "error":
                        exc = item[1]
                        if not headers_sent:
                            err_payload = json.dumps(
                                {"type": "error", "error": {"type": "api_error", "message": f"Local proxy error: {exc}"}}
                            ).encode("utf-8")
                            self.send_response(502)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(err_payload)))
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(err_payload)
                        else:
                            self.wfile.write(_format_sse_error(f"Local proxy error: {exc}"))
                            self.wfile.flush()
                        break
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                stop_evt.set()
                for c in conn_holder:
                    try:
                        c.close()
                    except Exception:
                        pass

        def _forward(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length > 0 else b""
            is_stream = False

            if method == "POST" and self.path.startswith("/v1/messages") and body:
                body, is_stream = prepare_anthropic_payload(body)

            headers: dict[str, str] = {}
            for key, val in self.headers.items():
                low = key.lower()
                if low in ("host", "content-length", "accept-encoding", "connection"):
                    continue
                headers[key] = val
            headers["Accept-Encoding"] = "identity"
            headers["Connection"] = "close"
            if body or method in ("POST", "PUT", "PATCH"):
                headers["Content-Length"] = str(len(body))

            if is_stream:
                self._forward_streaming(method, headers, body)
                return

            # timeout=None: sin corte por inactividad si llama-server tarda mucho
            conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=None)
            try:
                conn.request(method, self.path, body=body if body else None, headers=headers)
                resp = conn.getresponse()

                self.send_response(resp.status, resp.reason)
                for key, val in resp.getheaders():
                    low = key.lower()
                    if low in ("transfer-encoding", "content-length", "connection"):
                        continue
                    self.send_header(key, val)
                self.send_header("Connection", "close")
                self.end_headers()

                while True:
                    chunk = resp.read1(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:
                err_payload = json.dumps(
                    {"type": "error", "error": {"type": "api_error", "message": f"Local proxy error: {exc}"}}
                ).encode("utf-8")
                try:
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_payload)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err_payload)
                except Exception:
                    pass
            finally:
                conn.close()

        def do_GET(self) -> None:
            self._forward("GET")

        def do_POST(self) -> None:
            self._forward("POST")

        def do_PUT(self) -> None:
            self._forward("PUT")

        def do_DELETE(self) -> None:
            self._forward("DELETE")

        def do_OPTIONS(self) -> None:
            self._forward("OPTIONS")

        def log_message(self, format: str, *args: Any) -> None:
            return

    return AnthropicSanitizerHandler


def _resolve_claude_bin() -> str | None:
    if os.name == "nt":
        for name in ("claude.cmd", "claude.exe", "claude"):
            found = shutil.which(name)
            if found:
                return found
    override = os.environ.get("AI_CLAUDE_BIN", "").strip()
    if override and os.path.exists(override):
        if os.name != "nt" or override.lower().endswith((".exe", ".cmd", ".bat")):
            return override
    found = shutil.which("claude")
    if found:
        return found
    home_bin = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude")
    return home_bin if os.path.exists(home_bin) else None


def _parse_upstream() -> tuple[str, int]:
    base_url = os.environ.get("ANTHROPIC_BASE_URL", "").strip()
    if base_url:
        parsed = urllib.parse.urlparse(base_url)
        if parsed.hostname and parsed.port:
            return parsed.hostname, parsed.port
    port = int(os.environ.get("PORT", "1234"))
    return "127.0.0.1", port


def _query_server_n_ctx(upstream_host: str, upstream_port: int) -> int | None:
    """Query active llama-server /props so Claude Code knows exact runtime n_ctx."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{upstream_host}:{upstream_port}/props", timeout=2.0) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        n_ctx = int((data.get("default_generation_settings") or {}).get("n_ctx") or 0)
        return n_ctx if n_ctx > 0 else None
    except Exception:
        return None


def main() -> int:
    claude_bin = _resolve_claude_bin()
    if not claude_bin:
        print("[AI-CLAUDE] Error: no se encontro el ejecutable 'claude' en el sistema.", file=sys.stderr)
        return 1

    upstream_host, upstream_port = _parse_upstream()
    handler = _make_handler(upstream_host, upstream_port)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    proxy_port = server.server_address[1]

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    env = os.environ.copy()
    env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{proxy_port}"
    # Mantener solo ANTHROPIC_AUTH_TOKEN evita warning duplicado y diálogo de API key
    if env.get("ANTHROPIC_AUTH_TOKEN"):
        env.pop("ANTHROPIC_API_KEY", None)

    real_n_ctx = _query_server_n_ctx(upstream_host, upstream_port)
    if real_n_ctx:
        compact_win = max(4096, int(real_n_ctx * 0.72))
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(real_n_ctx)
        env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(compact_win)
        print(
            f"[AI-CLAUDE] Contexto real llama-server: {real_n_ctx:,} tokens "
            f"(auto-compact al 72%: {compact_win:,})",
            file=sys.stderr,
        )

    cli_args = list(sys.argv[1:])
    if os.environ.get("AI_CLAUDE_STEP_BY_STEP", "1").lower() not in ("0", "off", "false", "no"):
        if "--append-system-prompt" not in cli_args:
            step_prompt = (
                "MODO EXPLICATIVO PASO A PASO (estilo Antigravity): "
                "1) Mantén tu <think> breve (< 500 tokens). "
                "2) Antes de usar herramientas, escribe en español 1-2 frases explicando qué archivo o comando vas a inspeccionar/editar y por qué. "
                "3) Después de editar o ejecutar pruebas, explica qué cambió y su resultado exacto. "
                "4) Para ahorrar contexto, lee archivos largos por rangos (offset/limit) y evita Glob masivos en carpetas grandes."
            )
            cli_args = ["--append-system-prompt", step_prompt, *cli_args]

    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        proc = subprocess.run([claude_bin, *cli_args], env=env)
        return proc.returncode
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        server.shutdown()
        server.server_close()
        try:
            lib_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
            if lib_dir not in sys.path:
                sys.path.insert(0, lib_dir)
            from savings_tracker import sync_all_sessions
            sync_all_sessions(quiet=True)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
