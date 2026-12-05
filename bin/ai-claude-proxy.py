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
import shutil
import signal
import subprocess
import sys
import threading
import urllib.parse
from typing import Any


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


def sanitize_anthropic_payload(body: bytes) -> bytes:
    """Move any `role == 'system'` entries in `messages` into top-level `system`."""
    try:
        data = json.loads(body)
    except Exception:
        return body

    if not isinstance(data, dict) or "messages" not in data:
        return body

    messages = data.get("messages")
    if not isinstance(messages, list):
        return body

    if not any(isinstance(m, dict) and m.get("role") == "system" for m in messages):
        return body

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
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


def _make_handler(upstream_host: str, upstream_port: int) -> type[http.server.BaseHTTPRequestHandler]:
    class AnthropicSanitizerHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def _forward(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length > 0 else b""

            if method == "POST" and self.path.startswith("/v1/messages") and body:
                body = sanitize_anthropic_payload(body)

            headers: dict[str, str] = {}
            for key, val in self.headers.items():
                low = key.lower()
                if low in ("host", "content-length", "accept-encoding", "connection"):
                    continue
                headers[key] = val
            headers["Accept-Encoding"] = "identity"
            if body or method in ("POST", "PUT", "PATCH"):
                headers["Content-Length"] = str(len(body))

            conn = http.client.HTTPConnection(upstream_host, upstream_port, timeout=600)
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
            except BrokenPipeError:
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

    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        proc = subprocess.run([claude_bin, *sys.argv[1:]], env=env)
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
