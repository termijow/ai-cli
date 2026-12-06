#!/usr/bin/env python3
"""
ai-sync-savings.py - Synchronize Qwen CLI, Claude Code, Pi Agent & Hermes token usage and savings
Automatically scans local sessions across Qwen, Claude Code, Pi Coding Agent and Hermes Agent,
calculates simulated savings against Claude Fable 5 pricing, and records them in
SQLite (~/.ai_cli_db.db) and ~/.ai_cli_savings.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "lib"))

from savings_tracker import (  # noqa: E402, F401
    BASELINE_CUTOFF,
    INPUT_PRICE_PER_TOKEN,
    OUTPUT_PRICE_PER_TOKEN,
    collect_hermes_sessions,
    get_current_savings,
    init_db,
    is_local_model_ref,
    parse_claude_chat_session,
    parse_pi_session_file,
    parse_qwen_chat_session,
    record_session_delta,
    record_usage,
    set_current_savings,
    sync_all_sessions,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sincronizar uso y ahorro local (Qwen, Claude Code, Pi y Hermes) con AI-CLI"
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="Modo silencioso")
    parser.add_argument("--force-all", action="store_true", help="Forzar reimportación de todas las sesiones")
    args = parser.parse_args()

    sync_all_sessions(quiet=args.quiet, force_all=args.force_all)


if __name__ == "__main__":
    main()
