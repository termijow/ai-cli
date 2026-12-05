#!/usr/bin/env python3
"""Shared local-LLM token & API-equivalent savings tracker (Alcancía).

Tracks token usage across ALL local model runners (Arena Loop Engineering,
Arena Single-Shot, Pi Coding Agent, Hermes Agent, Claude Code local proxy,
Qwen Code local CLI, Web Studio chat, and core CLI calls) using Claude Fable 5
reference pricing ($10.00 / 1M input tokens, $50.00 / 1M output tokens).

Paths are resolved dynamically from Path.home() / environment variables so tests
can isolate state safely via HOME / USERPROFILE / LOCALAPPDATA / HERMES_HOME.
"""

from __future__ import annotations

import glob
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Claude Fable 5 pricing reference
INPUT_PRICE_PER_TOKEN = 0.0000100   # $10.00 / 1M tokens
OUTPUT_PRICE_PER_TOKEN = 0.0000500  # $50.00 / 1M tokens

BASELINE_CUTOFF = "2026-08-28T00:00:00Z"

_CLOUD_MODEL_PREFIXES = (
    "claude-",
    "gpt-",
    "o1-",
    "o3-",
    "o4-",
    "chatgpt-",
    "gemini-",
    "deepseek-chat",
    "deepseek-reasoner",
)
_CLOUD_PROVIDERS = {
    "anthropic",
    "openai",
    "google",
    "openrouter",
    "groq",
    "xai",
    "azure",
    "bedrock",
    "vertex",
}


def get_db_file() -> Path:
    return Path.home() / ".ai_cli_db.db"


def get_savings_file() -> Path:
    return Path.home() / ".ai_cli_savings"


def get_history_dir() -> Path:
    return Path.home() / ".ai_cli_history"


def get_history_file() -> Path:
    return get_history_dir() / "queries.jsonl"


def get_qwen_projects_dir() -> Path:
    return Path.home() / ".qwen" / "projects"


def get_claude_projects_dir() -> Path:
    return Path.home() / ".claude" / "projects"


def get_pi_session_dirs() -> list[Path]:
    dirs: list[Path] = []
    env_dir = os.environ.get("PI_CODING_AGENT_SESSION_DIR", "").strip()
    if env_dir:
        dirs.append(Path(env_dir))
    agent_dir = os.environ.get("PI_CODING_AGENT_DIR", "").strip()
    if agent_dir:
        dirs.append(Path(agent_dir) / "sessions")
    dirs.append(Path.home() / ".pi" / "agent" / "sessions")

    unique: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = str(d)
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


def get_hermes_db_paths() -> list[Path]:
    candidates: list[Path] = []
    hermes_home = os.environ.get("HERMES_HOME", "").strip()
    if hermes_home:
        candidates.append(Path(hermes_home) / "state.db")
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "hermes" / "state.db")
    candidates.append(Path.home() / ".hermes" / "state.db")

    unique: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        key = str(p).lower()
        if key not in seen and p.exists():
            seen.add(key)
            unique.append(p)
    return unique


def is_local_model_ref(
    model: str | None = None,
    provider: str | None = None,
    base_url: str | None = None,
) -> bool:
    """Return True if usage clearly belongs to a local llama.cpp / local model."""
    url = (base_url or "").strip().lower()
    if url:
        local_hosts = ("127.0.0.1", "localhost", "0.0.0.0", "::1", "[::1]")
        if any(h in url for h in local_hosts):
            return True
        if url.startswith(("http://", "https://")):
            return False

    m = (model or "").strip().lower()
    if m == "<synthetic>":
        return False
    if m in ("localmodel", "local-model", "local") or ".gguf" in m or "local" in m:
        return True

    prov = (provider or "").strip().lower()
    if prov in ("local", "llamacpp", "llama.cpp", "llama-server"):
        return True
    if prov in _CLOUD_PROVIDERS:
        return False

    if m.startswith(_CLOUD_MODEL_PREFIXES):
        return False

    # If provider/model are both ambiguous/empty, reject when provider suggests cloud
    return bool(m or prov)


def init_db(conn: sqlite3.Connection) -> None:
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS usage_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT DEFAULT (datetime('now')),
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            input_cost REAL DEFAULT 0.00,
            output_savings REAL DEFAULT 0.00,
            total_savings REAL DEFAULT 0.00
        );
    """)
    cols = {row[1] for row in cursor.execute("PRAGMA table_info(usage_logs)").fetchall()}
    for col_name, col_type in (("query_type", "TEXT"), ("model", "TEXT"), ("session_id", "TEXT")):
        if col_name not in cols:
            cursor.execute(f"ALTER TABLE usage_logs ADD COLUMN {col_name} {col_type};")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS imported_sessions (
            session_id TEXT PRIMARY KEY,
            last_input_tokens INTEGER DEFAULT 0,
            last_output_tokens INTEGER DEFAULT 0,
            last_savings REAL DEFAULT 0.0,
            updated_at TEXT
        );
    """)
    conn.commit()


def _parse_float_safe(text: str) -> float:
    try:
        return float((text or "").strip().replace("\r", ""))
    except Exception:
        return 0.0


def get_current_savings(conn: sqlite3.Connection | None = None) -> float:
    file_val = 0.0
    savings_file = get_savings_file()
    if savings_file.exists():
        try:
            file_val = _parse_float_safe(savings_file.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            file_val = 0.0

    db_val = 0.0
    if conn is not None:
        try:
            res = conn.execute("SELECT COALESCE(MAX(total_savings), 0.0) FROM usage_logs").fetchone()
            if res and res[0] is not None:
                db_val = float(res[0])
        except Exception:
            db_val = 0.0
    else:
        db_file = get_db_file()
        if db_file.exists():
            try:
                with sqlite3.connect(str(db_file), timeout=15) as c:
                    res = c.execute("SELECT COALESCE(MAX(total_savings), 0.0) FROM usage_logs").fetchone()
                    if res and res[0] is not None:
                        db_val = float(res[0])
            except Exception:
                db_val = 0.0

    return max(file_val, db_val)


def set_current_savings(amount: float) -> None:
    savings_file = get_savings_file()
    savings_file.write_text(f"{amount:.2f}\n", encoding="utf-8")


def _format_local_timestamp(ts_value: Any = None) -> str:
    if isinstance(ts_value, (int, float)) and ts_value > 0:
        try:
            return datetime.fromtimestamp(float(ts_value)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    if isinstance(ts_value, str) and ts_value.strip():
        raw = ts_value.strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            if len(raw) >= 19 and raw[4] == "-" and raw[10] in (" ", "T"):
                return raw[:19].replace("T", " ")
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _append_history_entry(entry: dict[str, Any]) -> None:
    history_dir = get_history_dir()
    history_dir.mkdir(parents=True, exist_ok=True)
    history_file = get_history_file()
    try:
        with open(history_file, "a", encoding="utf-8") as hf:
            hf.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def record_usage(
    prompt_tokens: int,
    completion_tokens: int,
    query_type: str = "local",
    model: str | None = None,
    session_id: str | None = None,
    timestamp: Any = None,
) -> dict[str, Any]:
    """Record a single turn/usage event in SQLite, ~/.ai_cli_savings and queries.jsonl.

    Stores 4-decimal cumulative `total_savings` in SQLite so sequential sub-cent
    queries accumulate accurately instead of being truncated at $0.005 rounding.
    """
    in_tok = max(0, int(prompt_tokens or 0))
    out_tok = max(0, int(completion_tokens or 0))
    if in_tok == 0 and out_tok == 0:
        return {"recorded": False, "delta_savings": 0.0, "total_savings": get_current_savings()}

    input_cost = in_tok * INPUT_PRICE_PER_TOKEN
    output_cost = out_tok * OUTPUT_PRICE_PER_TOKEN
    delta_saving = input_cost + output_cost
    local_ts_str = _format_local_timestamp(timestamp)

    db_file = get_db_file()
    with sqlite3.connect(str(db_file), timeout=15) as conn:
        init_db(conn)
        prev_total = get_current_savings(conn)
        new_total = round(prev_total + delta_saving, 4)
        conn.execute(
            """INSERT INTO usage_logs
               (created_at, input_tokens, output_tokens, input_cost, output_savings, total_savings, query_type, model, session_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                local_ts_str,
                in_tok,
                out_tok,
                round(input_cost, 4),
                round(output_cost, 4),
                new_total,
                query_type,
                model,
                session_id,
            ),
        )
        conn.commit()

    set_current_savings(new_total)
    entry: dict[str, Any] = {
        "timestamp": local_ts_str,
        "query_type": query_type,
        "prompt_tokens": in_tok,
        "completion_tokens": out_tok,
        "savings": round(delta_saving, 4),
        "total_savings": round(new_total, 2),
    }
    if session_id:
        entry["session_id"] = session_id
    if model:
        entry["model"] = model
    _append_history_entry(entry)

    return {
        "recorded": True,
        "prompt_tokens": in_tok,
        "completion_tokens": out_tok,
        "delta_savings": round(delta_saving, 4),
        "total_savings": new_total,
    }


def record_session_delta(
    session_id: str,
    cumulative_input_tokens: int,
    cumulative_output_tokens: int,
    query_type: str = "local",
    model: str | None = None,
    timestamp: Any = None,
) -> dict[str, Any]:
    """Idempotently record only unseen token deltas for a persistent session ID."""
    curr_in = max(0, int(cumulative_input_tokens or 0))
    curr_out = max(0, int(cumulative_output_tokens or 0))
    if curr_in == 0 and curr_out == 0:
        return {"recorded": False, "delta_in": 0, "delta_out": 0}

    local_ts_str = _format_local_timestamp(timestamp)
    iso_ts = (
        timestamp
        if isinstance(timestamp, str) and timestamp
        else datetime.now(timezone.utc).isoformat()
    )

    db_file = get_db_file()
    with sqlite3.connect(str(db_file), timeout=15) as conn:
        init_db(conn)
        prev = conn.execute(
            "SELECT last_input_tokens, last_output_tokens FROM imported_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if prev:
            delta_in = max(0, curr_in - int(prev[0] or 0))
            delta_out = max(0, curr_out - int(prev[1] or 0))
        else:
            delta_in = curr_in
            delta_out = curr_out

        if delta_in == 0 and delta_out == 0:
            return {"recorded": False, "delta_in": 0, "delta_out": 0}

        input_cost = delta_in * INPUT_PRICE_PER_TOKEN
        output_cost = delta_out * OUTPUT_PRICE_PER_TOKEN
        delta_saving = input_cost + output_cost
        prev_total = get_current_savings(conn)
        new_total = round(prev_total + delta_saving, 4)

        conn.execute(
            """INSERT INTO usage_logs
               (created_at, input_tokens, output_tokens, input_cost, output_savings, total_savings, query_type, model, session_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                local_ts_str,
                delta_in,
                delta_out,
                round(input_cost, 4),
                round(output_cost, 4),
                new_total,
                query_type,
                model,
                session_id,
            ),
        )
        conn.execute(
            """REPLACE INTO imported_sessions
               (session_id, last_input_tokens, last_output_tokens, last_savings, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            (session_id, curr_in, curr_out, round(delta_saving, 4), str(iso_ts)),
        )
        conn.commit()

    set_current_savings(new_total)
    entry: dict[str, Any] = {
        "timestamp": local_ts_str,
        "query_type": query_type,
        "session_id": session_id,
        "prompt_tokens": delta_in,
        "completion_tokens": delta_out,
        "savings": round(delta_saving, 4),
        "total_savings": round(new_total, 2),
    }
    if model:
        entry["model"] = model
    _append_history_entry(entry)

    return {
        "recorded": True,
        "delta_in": delta_in,
        "delta_out": delta_out,
        "delta_savings": round(delta_saving, 4),
        "total_savings": new_total,
    }


def parse_qwen_chat_session(jsonl_path: Path) -> dict[str, Any] | None:
    session_id = f"qwen_{jsonl_path.stem}" if not jsonl_path.stem.startswith("qwen_") else jsonl_path.stem
    # Preserve backwards-compatible ID if already recorded without prefix in older DBs
    legacy_id = jsonl_path.stem
    total_in = 0
    total_out = 0
    total_cached = 0
    last_timestamp = None
    model_name = None

    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    ui_event = data.get("systemPayload", {}).get("uiEvent", {})
                    if ui_event.get("event.name") == "qwen-code.api_response":
                        ev_model = ui_event.get("model") or data.get("model")
                        if ev_model and not is_local_model_ref(model=ev_model, provider="local"):
                            continue
                        if ev_model:
                            model_name = ev_model
                        total_in += int(ui_event.get("input_token_count", 0) or 0)
                        total_out += int(ui_event.get("output_token_count", 0) or 0)
                        total_cached += int(ui_event.get("cached_content_token_count", 0) or 0)
                        ts = ui_event.get("event.timestamp") or data.get("timestamp")
                        if ts:
                            last_timestamp = ts
                except Exception:
                    continue
    except Exception:
        return None

    if total_in == 0 and total_out == 0:
        return None

    return {
        "session_id": legacy_id,
        "alt_session_ids": [session_id],
        "query_type": "qwen",
        "model": model_name,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cached_tokens": total_cached,
        "last_timestamp": last_timestamp,
        "path": str(jsonl_path),
    }


def parse_claude_chat_session(jsonl_path: Path) -> dict[str, Any] | None:
    session_id = f"claude_{jsonl_path.stem}"
    seen_msg_ids: set[str] = set()
    total_in = 0
    total_out = 0
    total_cached = 0
    last_timestamp = None
    model_name = None

    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                    if data.get("type") != "assistant":
                        continue
                    msg = data.get("message", {})
                    if not isinstance(msg, dict):
                        continue
                    msg_model = msg.get("model")
                    if not is_local_model_ref(model=msg_model):
                        continue
                    mid = msg.get("id")
                    if mid and mid in seen_msg_ids:
                        continue
                    if mid:
                        seen_msg_ids.add(mid)

                    usage = msg.get("usage", {}) or {}
                    in_toks = int(usage.get("input_tokens", 0) or 0)
                    cache_read = int(usage.get("cache_read_input_tokens", 0) or 0)
                    cache_create = int(usage.get("cache_creation_input_tokens", 0) or 0)
                    out_toks = int(usage.get("output_tokens", 0) or 0)

                    total_in += in_toks + cache_read + cache_create
                    total_out += out_toks
                    total_cached += cache_read
                    if msg_model:
                        model_name = msg_model
                    ts = data.get("timestamp")
                    if ts:
                        last_timestamp = ts
                except Exception:
                    continue
    except Exception:
        return None

    if total_in == 0 and total_out == 0:
        return None

    return {
        "session_id": session_id,
        "query_type": "claude",
        "model": model_name,
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cached_tokens": total_cached,
        "last_timestamp": last_timestamp,
        "path": str(jsonl_path),
    }


def parse_pi_session_file(
    jsonl_path: Path,
    query_type: str = "pi",
    model_override: str | None = None,
) -> dict[str, Any] | None:
    """Parse a Pi Coding Agent session JSONL (v3 format) for local model tokens."""
    session_header_id = None
    total_in = 0
    total_out = 0
    total_cached = 0
    last_timestamp = None
    model_name = model_override

    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except Exception:
                    continue

                etype = data.get("type")
                if etype == "session":
                    sid = data.get("id")
                    if sid:
                        session_header_id = str(sid)
                    if data.get("timestamp"):
                        last_timestamp = data["timestamp"]
                    continue

                usage = None
                msg_model = None
                msg_provider = None

                if etype == "message":
                    msg = data.get("message", {})
                    if isinstance(msg, dict) and msg.get("role") == "assistant":
                        usage = msg.get("usage")
                        msg_model = msg.get("model")
                        msg_provider = msg.get("provider")
                elif etype in ("usage", "compaction", "branch_summary"):
                    usage = data.get("usage")
                    msg_model = data.get("model")
                    msg_provider = data.get("provider")

                if isinstance(usage, dict):
                    if (msg_model or msg_provider) and not is_local_model_ref(
                        model=msg_model, provider=msg_provider
                    ):
                        continue
                    in_toks = (
                        int(usage.get("input", 0) or 0)
                        + int(usage.get("cacheRead", 0) or 0)
                        + int(usage.get("cacheWrite", 0) or 0)
                    )
                    out_toks = int(usage.get("output", 0) or 0)
                    if in_toks == 0 and out_toks == 0 and usage.get("totalTokens"):
                        # Fallback if provider filled only totalTokens
                        out_toks = int(usage.get("totalTokens", 0) or 0)
                    total_in += in_toks
                    total_out += out_toks
                    total_cached += int(usage.get("cacheRead", 0) or 0)
                    if msg_model and not model_override:
                        model_name = msg_model
                    ts = data.get("timestamp")
                    if ts:
                        last_timestamp = ts
    except Exception:
        return None

    if total_in == 0 and total_out == 0:
        return None

    canonical_id = session_header_id or jsonl_path.stem
    return {
        "session_id": f"pi_{canonical_id}",
        "query_type": query_type,
        "model": model_name or "localmodel",
        "input_tokens": total_in,
        "output_tokens": total_out,
        "cached_tokens": total_cached,
        "last_timestamp": last_timestamp,
        "path": str(jsonl_path),
    }


def collect_hermes_sessions() -> list[dict[str, Any]]:
    """Read local-model usage rows from Hermes state.db cleanly (read-only)."""
    results: list[dict[str, Any]] = []
    for db_path in get_hermes_db_paths():
        try:
            uri = f"file:{db_path.as_posix()}?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=5) as hconn:
                tables = {
                    r[0]
                    for r in hconn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "session_model_usage" in tables and "sessions" in tables:
                    rows = hconn.execute("""
                        SELECT
                            smu.session_id,
                            smu.model,
                            smu.billing_provider,
                            smu.billing_base_url,
                            smu.input_tokens,
                            smu.output_tokens,
                            smu.cache_read_tokens,
                            smu.cache_write_tokens,
                            COALESCE(smu.last_seen, s.ended_at, s.started_at)
                        FROM session_model_usage smu
                        LEFT JOIN sessions s ON s.id = smu.session_id
                    """).fetchall()
                elif "sessions" in tables:
                    rows = hconn.execute("""
                        SELECT
                            id,
                            model,
                            billing_provider,
                            billing_base_url,
                            input_tokens,
                            output_tokens,
                            cache_read_tokens,
                            cache_write_tokens,
                            COALESCE(ended_at, last_activity_at, started_at)
                        FROM sessions
                    """).fetchall()
                else:
                    rows = []

                mtime = db_path.stat().st_mtime if db_path.exists() else 0
                for row in rows:
                    sid, model, provider, base_url, in_t, out_t, cr_t, cw_t, ts = row
                    if not is_local_model_ref(model=model, provider=provider, base_url=base_url):
                        continue
                    tot_in = int(in_t or 0) + int(cr_t or 0) + int(cw_t or 0)
                    tot_out = int(out_t or 0)
                    if tot_in == 0 and tot_out == 0:
                        continue
                    ts_epoch = float(ts or mtime or 0)
                    iso_ts = (
                        datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()
                        if ts_epoch > 0
                        else datetime.now(timezone.utc).isoformat()
                    )
                    results.append({
                        "session_id": f"hermes_{sid}_{model or 'local'}",
                        "query_type": "hermes",
                        "model": model or "localmodel",
                        "input_tokens": tot_in,
                        "output_tokens": tot_out,
                        "cached_tokens": int(cr_t or 0),
                        "last_timestamp": iso_ts,
                        "mtime": ts_epoch or mtime,
                        "path": str(db_path),
                    })
        except Exception:
            continue
    return results


def sync_all_sessions(quiet: bool = False, force_all: bool = False) -> int:
    """Sync Qwen, Claude, Pi and Hermes local sessions idempotently to Alcancía."""
    all_sessions_info: list[dict[str, Any]] = []
    seen_session_keys: set[str] = set()

    def _add_session(info: dict[str, Any] | None) -> None:
        if not info:
            return
        sid = info["session_id"]
        if sid in seen_session_keys:
            return
        seen_session_keys.add(sid)
        all_sessions_info.append(info)

    qwen_dir = get_qwen_projects_dir()
    if qwen_dir.exists():
        for p in glob.glob(str(qwen_dir / "*" / "chats" / "*.jsonl")):
            f = Path(p)
            info = parse_qwen_chat_session(f)
            if info:
                info["mtime"] = f.stat().st_mtime if f.exists() else 0
                _add_session(info)

    claude_dir = get_claude_projects_dir()
    if claude_dir.exists():
        claude_files = [
            Path(p) for p in glob.glob(str(claude_dir / "*" / "*.jsonl"))
        ] + [
            Path(p) for p in glob.glob(str(claude_dir / "*" / "*" / "subagents" / "*.jsonl"))
        ]
        for f in claude_files:
            info = parse_claude_chat_session(f)
            if info:
                info["mtime"] = f.stat().st_mtime if f.exists() else 0
                _add_session(info)

    for pi_dir in get_pi_session_dirs():
        if not pi_dir.exists():
            continue
        for f in pi_dir.rglob("*.jsonl"):
            info = parse_pi_session_file(f)
            if info:
                info["mtime"] = f.stat().st_mtime if f.exists() else 0
                _add_session(info)

    for info in collect_hermes_sessions():
        _add_session(info)

    if not all_sessions_info:
        if not quiet:
            print("No se encontraron sesiones locales (Qwen/Claude/Pi/Hermes) para sincronizar.")
        return 0

    all_sessions_info.sort(key=lambda s: float(s.get("mtime", 0) or 0))

    db_file = get_db_file()
    with sqlite3.connect(str(db_file), timeout=15) as conn:
        init_db(conn)
        cursor = conn.cursor()

        existing_imports: dict[str, dict[str, Any]] = {}
        rows = cursor.execute(
            "SELECT session_id, last_input_tokens, last_output_tokens, last_savings FROM imported_sessions"
        ).fetchall()
        is_first_run = (len(rows) == 0) and (get_current_savings(conn) == 0.0)

        for row in rows:
            existing_imports[row[0]] = {
                "last_input_tokens": int(row[1] or 0),
                "last_output_tokens": int(row[2] or 0),
                "last_savings": float(row[3] or 0.0),
            }

        current_total_savings = get_current_savings(conn)
        synced_count = 0
        total_tokens_added = 0
        total_savings_added = 0.0

        for info in all_sessions_info:
            session_id = info["session_id"]
            curr_in = int(info["input_tokens"])
            curr_out = int(info["output_tokens"])
            raw_ts = info.get("last_timestamp") or datetime.now(timezone.utc).isoformat()
            query_type = info.get("query_type", "local")
            model_name = info.get("model")

            if is_first_run and not force_all and isinstance(raw_ts, str) and raw_ts < BASELINE_CUTOFF:
                cursor.execute(
                    """REPLACE INTO imported_sessions
                       (session_id, last_input_tokens, last_output_tokens, last_savings, updated_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (session_id, curr_in, curr_out, 0.0, raw_ts),
                )
                continue

            prev_record = existing_imports.get(session_id)
            if prev_record:
                delta_in = max(0, curr_in - prev_record["last_input_tokens"])
                delta_out = max(0, curr_out - prev_record["last_output_tokens"])
            else:
                delta_in = curr_in
                delta_out = curr_out

            if delta_in == 0 and delta_out == 0:
                continue

            input_cost = delta_in * INPUT_PRICE_PER_TOKEN
            output_cost = delta_out * OUTPUT_PRICE_PER_TOKEN
            delta_saving = input_cost + output_cost
            current_total_savings = round(current_total_savings + delta_saving, 4)

            local_ts_str = _format_local_timestamp(raw_ts)

            cursor.execute(
                """INSERT INTO usage_logs
                   (created_at, input_tokens, output_tokens, input_cost, output_savings, total_savings, query_type, model, session_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    local_ts_str,
                    delta_in,
                    delta_out,
                    round(input_cost, 4),
                    round(output_cost, 4),
                    current_total_savings,
                    query_type,
                    model_name,
                    session_id,
                ),
            )

            cursor.execute(
                """REPLACE INTO imported_sessions
                   (session_id, last_input_tokens, last_output_tokens, last_savings, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (session_id, curr_in, curr_out, round(delta_saving, 4), str(raw_ts)),
            )
            existing_imports[session_id] = {
                "last_input_tokens": curr_in,
                "last_output_tokens": curr_out,
                "last_savings": round(delta_saving, 4),
            }

            entry: dict[str, Any] = {
                "timestamp": local_ts_str,
                "query_type": query_type,
                "session_id": session_id,
                "prompt_tokens": delta_in,
                "completion_tokens": delta_out,
                "savings": round(delta_saving, 4),
                "total_savings": round(current_total_savings, 2),
            }
            if model_name:
                entry["model"] = model_name
            _append_history_entry(entry)

            synced_count += 1
            total_tokens_added += (delta_in + delta_out)
            total_savings_added += delta_saving

            if not quiet:
                short_id = session_id.replace("claude_", "").replace("hermes_", "").replace("pi_", "")[:10]
                tag = f"[{query_type.upper()}]"
                print(f"✨ {tag} Sesión {short_id}... | +{delta_in:,} in / +{delta_out:,} out | +${delta_saving:.4f} USD")

        conn.commit()

        if synced_count > 0:
            set_current_savings(current_total_savings)
            if not quiet:
                print(f"\n💰 Total Ahorrado actualizado: ${current_total_savings:.2f} USD (+${total_savings_added:.4f} USD)")
                print(f"📊 Tokens nuevos registrados: {total_tokens_added:,} tokens en {synced_count} sesión(es).")
        elif not quiet:
            print("✓ Alcancía al día: no hay nuevas consultas pendientes por sincronizar.")

        return synced_count
