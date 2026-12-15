"""Multi-domain Vals / Artificial Analysis style local LLM benchmark evaluator for ai-cli."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import re
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

try:
    from .snake_verifier import evaluate_snake_html, extract_html_code
    from .vending_sim import (
        calc_cost_usd_1_5,
        run_vending_simulation,
        stream_chat_completion,
    )
except ImportError:
    from snake_verifier import evaluate_snake_html, extract_html_code
    from vending_sim import (
        calc_cost_usd_1_5,
        run_vending_simulation,
        stream_chat_completion,
    )


DEFAULT_PORTAL_URL = "https://ai-portal.prismabitetesting.xyz"

DOMAIN_WEIGHTS: dict[str, float] = {
    "code": 0.22,
    "math": 0.16,
    "reasoning": 0.16,
    "writing": 0.12,
    "knowledge": 0.10,
    "agentic": 0.10,
    "commerce": 0.14,
}

DOMAIN_LABELS: dict[str, str] = {
    "code": "Código Ejecutable",
    "math": "Matemáticas",
    "reasoning": "Razonamiento",
    "commerce": "Sim. Capital ($500→$)",
    "writing": "Redacción (IFEval)",
    "knowledge": "Conocimiento",
    "agentic": "Agéntico & JSON",
}

KNOWN_BPW: dict[str, float] = {
    "BF16": 16.0,
    "F16": 16.0,
    "UD-Q8_K_XL": 8.65,
    "Q8_0": 8.5,
    "UD-Q6_K_XL": 6.60,
    "Q6_K": 6.56,
    "Q5_K_M": 5.68,
    "Q5_K_S": 5.54,
    "UD-Q4_K_XL": 4.95,
    "UD-Q4_K_M": 4.85,
    "Q4_K_M": 4.85,
    "Q4_K_S": 4.58,
    "Q4_0": 4.5,
    "IQ4_NL": 4.5,
    "IQ4_XS": 4.25,
    "Q3_K_M": 3.89,
    "UD-Q3_K_XL": 3.55,
    "IQ3_M": 3.66,
    "IQ3_XS": 3.3,
    "UD-IQ3_S": 3.15,
    "Q2_K": 3.05,
    "UD-Q2_K_XL": 2.35,
    "UD-IQ2_XXS": 2.15,
    "IQ2_XXS": 2.06,
    "UD-IQ1_M": 1.75,
    "PTQ1_0": 1.75,
    "UD-IQ1_S": 1.56,
}


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", text.strip().lower())
    return cleaned.strip("-.")


def _strip_think_tags(raw: str) -> str:
    text = (raw or "").strip()
    if "</think>" in text:
        return text.split("</think>")[-1].strip()
    if "<think>" in text:
        return text.split("<think>", 1)[0].strip()
    return text


def _strip_markdown_fences(raw: str) -> str:
    cleaned = _strip_think_tags(raw)
    fence = re.search(r"```(?:json|python|sql|html|htm)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        return fence.group(1).strip()
    return cleaned


def _extract_last_number(text: str) -> float | None:
    tokens = re.findall(r"-?\d+(?:,\d{3})*(?:\.\d+)?(?:/\d+(?:\.\d+)?)?", text)
    if not tokens:
        return None
    raw_tok = tokens[-1].replace(",", "")
    if "/" in raw_tok:
        num_s, den_s = raw_tok.split("/", 1)
        den = float(den_s)
        if den == 0:
            return None
        return float(num_s) / den
    return float(raw_tok)


def _check_expected_type(val: Any, expected: str) -> bool:
    if expected == "int":
        return isinstance(val, int) and not isinstance(val, bool)
    if expected == "float":
        return isinstance(val, (int, float)) and not isinstance(val, bool)
    if expected == "bool":
        return isinstance(val, bool)
    if expected == "str":
        return isinstance(val, str)
    return True


def _rows_equal(actual: list[tuple[Any, ...]], expected: list[list[Any]]) -> bool:
    if len(actual) != len(expected):
        return False
    for row_a, row_e in zip(actual, expected):
        if len(row_a) != len(row_e):
            return False
        for va, ve in zip(row_a, row_e):
            if isinstance(ve, float):
                try:
                    if abs(float(va) - ve) > 1e-3:
                        return False
                except Exception:
                    return False
            elif va != ve:
                return False
    return True


def _grade_ifeval_constraints(task: dict[str, Any], raw_post_think: str) -> bool:
    text = raw_post_think.strip()
    if not text:
        return False
    if task.get("no_markdown_fences") and "```" in text:
        return False

    words = re.findall(r"\b\w+(?:[-'.]\w+)*\b", text, flags=re.UNICODE)
    min_words = task.get("min_words")
    max_words = task.get("max_words")
    if min_words is not None and len(words) < int(min_words):
        return False
    if max_words is not None and len(words) > int(max_words):
        return False

    if "exact_bullets" in task:
        expected_bullets = int(task["exact_bullets"])
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if expected_bullets == 0:
            if any(re.match(r"^[-*•]\s+", line) for line in lines):
                return False
        else:
            if sum(1 for line in lines if line.startswith("- ")) != expected_bullets:
                return False

    if "exact_paragraphs" in task:
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
        if len(paragraphs) != int(task["exact_paragraphs"]):
            return False

    if "exact_sentences" in task:
        sentences = [s.strip() for s in re.split(r"[.!?]+(?!\d)(?:\s+|$)", text) if s.strip()]
        if len(sentences) != int(task["exact_sentences"]):
            return False

    if task.get("ends_with"):
        if not text.endswith(str(task["ends_with"])):
            return False

    text_lower = text.lower()
    for kw in task.get("required_keywords", []):
        if str(kw).lower() not in text_lower:
            return False

    for phrase in task.get("forbidden_phrases", []):
        p_low = str(phrase).lower().strip()
        if re.search(rf"(?<!\w){re.escape(p_low)}(?!\w)", text_lower):
            return False

    return True


def evaluate_task_detailed(task: dict[str, Any], response_text: str) -> dict[str, Any]:
    """Deterministically grade one Vals benchmark task response, returning score and diagnostics."""
    check_type = task["check_type"]

    if check_type == "snake_arena_html":
        html_code = extract_html_code(response_text)
        if not html_code.strip():
            return {
                "passed": False,
                "score": 0.0,
                "passed_checks": [],
                "failed_checks": ["No final HTML emitted (unclosed <think> or empty response)."],
            }
        score, _details, passed_checks, failed_checks = evaluate_snake_html(html_code, use_browser=True)
        thresh = float(task.get("pass_threshold", 60.0))
        return {
            "passed": score >= thresh,
            "score": float(score),
            "passed_checks": passed_checks,
            "failed_checks": failed_checks,
            "artifact_html": html_code,
        }

    if check_type == "python_suite_exec":
        cleaned = _strip_markdown_fences(response_text)
        class_name = str(task.get("class_name", "")).strip()
        cases = list(task.get("assertion_cases", []))
        if (class_name and f"class {class_name}" not in cleaned) or not cases:
            return {
                "passed": False,
                "score": 0.0,
                "passed_checks": [],
                "failed_checks": [f"Missing class {class_name}"],
            }
        prelude = "from __future__ import annotations\nfrom typing import Any, Optional, List, Dict\n"
        runner_lines = [
            prelude + cleaned,
            "import json as __json",
            "__cases = " + repr(cases),
            "__ok = []",
            "__bad = []",
            "for __idx, __c in enumerate(__cases, 1):",
            "    try:",
            "        exec(__c, dict(globals()))",
            "        __ok.append(f'Case {__idx} PASS')",
            "    except Exception as __exc:",
            "        __bad.append(f'Case {__idx} FAIL: {type(__exc).__name__}: {__exc}')",
            "print(__json.dumps({'ok': __ok, 'bad': __bad}))",
        ]
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", "\n".join(runner_lines)],
                capture_output=True,
                text=True,
                timeout=6,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                res_obj = json.loads(proc.stdout.strip().splitlines()[-1])
                ok_c = list(res_obj.get("ok", []))
                bad_c = list(res_obj.get("bad", []))
                sc = round((len(ok_c) / len(cases)) * 100.0, 1)
                thresh = float(task.get("pass_threshold", 75.0))
                return {"passed": sc >= thresh, "score": sc, "passed_checks": ok_c, "failed_checks": bad_c}
        except Exception as exc:
            return {"passed": False, "score": 0.0, "passed_checks": [], "failed_checks": [str(exc)]}
        return {"passed": False, "score": 0.0, "passed_checks": [], "failed_checks": ["Syntax or runtime error"]}

    ok = _evaluate_binary_task(task, response_text)
    return {"passed": ok, "score": 100.0 if ok else 0.0}


def evaluate_single_task(task: dict[str, Any], response_text: str) -> bool:
    """Deterministically grade one Vals benchmark task response."""
    return bool(evaluate_task_detailed(task, response_text).get("passed"))


def _evaluate_binary_task(task: dict[str, Any], response_text: str) -> bool:
    """Evaluate classic deterministic pass/fail tasks."""
    post_think = _strip_think_tags(response_text)
    cleaned = _strip_markdown_fences(response_text)
    check_type = task["check_type"]

    if check_type == "json_schema":
        try:
            obj = json.loads(cleaned)
        except Exception:
            return False
        if not isinstance(obj, dict):
            return False
        for key in task.get("required_keys", []):
            if key not in obj:
                return False
        for key, expected_t in task.get("expected_types", {}).items():
            if not _check_expected_type(obj.get(key), str(expected_t)):
                return False
        for key, val in task.get("expected_values", {}).items():
            if obj.get(key) != val:
                return False
        return True

    if check_type == "json_exact":
        try:
            return json.loads(cleaned) == task["expected_json"]
        except Exception:
            return False

    if check_type == "json_list_schema":
        try:
            arr = json.loads(cleaned)
        except Exception:
            return False
        if not isinstance(arr, list):
            return False
        if "expected_len" in task and len(arr) != int(task["expected_len"]):
            return False
        for idx, exp_item in enumerate(task.get("item_expected_values", [])):
            if idx >= len(arr) or not isinstance(arr[idx], dict):
                return False
            for k, v in exp_item.items():
                if arr[idx].get(k) != v:
                    return False
        return True

    if check_type == "integer_match":
        m = re.search(r"-?\d+", cleaned)
        return bool(m and int(m.group(0)) == int(task["expected_int"]))

    if check_type == "numeric_match":
        val = _extract_last_number(cleaned)
        if val is None:
            return False
        return abs(val - float(task["expected_number"])) <= float(task.get("tolerance", 1e-3))

    if check_type == "choice_match":
        expected = str(task["expected_choice"]).strip().lower()
        valid = [str(v).strip() for v in task.get("valid_choices", [])]
        stripped = re.sub(r"[\s\.\)\:\*`]+$", "", re.sub(r"^[\s\(\*`]+", "", cleaned))
        if stripped.lower() == expected:
            return True
        if valid:
            alt = "|".join(re.escape(v) for v in valid)
            matches = re.findall(rf"\b({alt})\b", cleaned, flags=re.IGNORECASE)
            if matches and matches[-1].lower() == expected:
                return True
        return False

    if check_type == "regex_all":
        return all(
            re.search(pattern, cleaned, flags=re.IGNORECASE | re.DOTALL)
            for pattern in task.get("patterns", [])
        )

    if check_type == "python_exec":
        fn_name = task["function_name"]
        assertions = task.get("assertions", [])
        prelude = (
            "from __future__ import annotations\n"
            "from typing import Any, Optional, List, Dict, Tuple, Set\n"
            "import math, heapq, bisect, collections\n"
        )
        script = f"{prelude}{cleaned}\n" + "\n".join(f"assert {a}" for a in assertions)
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", script],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return proc.returncode == 0 and f"def {fn_name}" in cleaned
        except Exception:
            return False

    if check_type == "sqlite_exec":
        sql = cleaned.strip().rstrip(";").strip()
        if not re.match(r"^(?:SELECT|WITH)\b", sql, flags=re.IGNORECASE) or ";" in sql:
            return False
        try:
            conn = sqlite3.connect(":memory:")
            conn.executescript(task["setup_sql"])
            rows = conn.execute(sql).fetchall()
            conn.close()
            return _rows_equal(rows, task.get("expected_rows", []))
        except Exception:
            return False

    if check_type == "ifeval_constraints":
        return _grade_ifeval_constraints(task, post_think)

    return False


def compute_vals_summary(
    tasks_detail: list[dict[str, Any]],
    *,
    avg_tps: float,
    vram_total_8k_mib: float,
    kl_divergence: float | None = None,
    commerce_score: float | None = None,
) -> dict[str, Any]:
    """Compute domain_scores, intelligence_index, token economics, and holistic overall_score."""
    per_dom: dict[str, list[float]] = {}
    json_tot = json_ok = code_tot = code_ok = 0
    total = len(tasks_detail)
    passed = 0
    total_in = 0
    total_out = 0
    total_reason = 0
    total_cost = 0.0
    total_dur = 0.0

    for item in tasks_detail:
        cat = str(item.get("category", "other"))
        ok = bool(item.get("passed"))
        sc_val = float(item.get("score", 100.0 if ok else 0.0))
        total_in += int(item.get("input_tokens", 0) or 0)
        total_out += int(item.get("output_tokens", 0) or 0)
        total_reason += int(item.get("reasoning_tokens", 0) or 0)
        total_cost += float(item.get("cost_usd_1_5", 0.0) or 0.0)
        total_dur += float(item.get("latency_s", 0.0) or 0.0)

        per_dom.setdefault(cat, []).append(sc_val)
        if ok:
            passed += 1
        if cat in ("json", "agentic"):
            json_tot += 1
            if ok:
                json_ok += 1
        elif cat == "code":
            code_tot += 1
            if ok:
                code_ok += 1

    domain_scores = {
        cat: round(sum(scores_list) / len(scores_list), 1) if scores_list else 0.0
        for cat, scores_list in per_dom.items()
    }
    if commerce_score is not None:
        domain_scores["commerce"] = round(max(0.0, min(100.0, commerce_score)), 1)

    weighted_sum = 0.0
    weight_tot = 0.0
    for dom, weight in DOMAIN_WEIGHTS.items():
        if dom in domain_scores:
            weighted_sum += domain_scores[dom] * weight
            weight_tot += weight
    intelligence_index = (
        round(weighted_sum / weight_tot, 1)
        if weight_tot > 0
        else round((passed / total) * 100.0, 1) if total else 0.0
    )

    eval_pass_rate = round(passed / total, 4) if total else 0.0
    kl = kl_divergence if kl_divergence is not None else 0.03
    quality_base = 100.0 * math.exp(-0.75 * max(0.0, kl))
    quality_score = round(0.70 * quality_base + 0.30 * (eval_pass_rate * 100.0), 1)
    speed_score = 100.0 * (1.0 - math.exp(-max(0.0, avg_tps) / 55.0))
    vram_gb = max(0.0, vram_total_8k_mib / 1024.0)
    vram_score = max(15.0, min(100.0, 100.0 * math.exp(-0.08 * max(0.0, vram_gb - 3.0))))
    overall_score = round(
        max(0.0, min(100.0, 0.72 * intelligence_index + 0.13 * quality_score + 0.10 * speed_score + 0.05 * vram_score)),
        1,
    )
    if total_cost == 0.0 and (total_in > 0 or total_out > 0):
        total_cost = calc_cost_usd_1_5(total_in, total_out)

    return {
        "eval_pass_rate": eval_pass_rate,
        "eval_json_valid_rate": round(json_ok / json_tot, 4) if json_tot else 0.0,
        "eval_code_pass_rate": round(code_ok / code_tot, 4) if code_tot else 0.0,
        "domain_scores": domain_scores,
        "intelligence_index": intelligence_index,
        "quality_score_est": quality_score,
        "overall_score": overall_score,
        "passed_count": passed,
        "total_count": total,
        "total_input_tokens": total_in,
        "total_output_tokens": total_out,
        "total_reasoning_tokens": total_reason,
        "simulated_cost_usd_1_5": round(total_cost, 6),
        "total_eval_duration_s": round(total_dur, 2),
    }


class StreamingValsConsole:
    """Live ANSI TUI console printing tokens, $1/$5 cost, TTFT, and per-task progress."""

    def __init__(self, *, model_label: str = "", hardware_label: str = "", total_tasks: int = 25, stream_tokens: bool = True) -> None:
        self.model_label = model_label
        self.hardware_label = hardware_label
        self.total_tasks = total_tasks
        self.stream_tokens = stream_tokens
        self._in_reason: bool | None = None
        self.cum_in = 0
        self.cum_out = 0
        self.cum_cost = 0.0
        self.started_at = time.time()

    def on_task_start(self, idx: int, task_id: str, category: str) -> None:
        self._in_reason = None
        if self.stream_tokens:
            elapsed = time.time() - self.started_at
            print(
                f"\n\033[1;34m┌─ [{idx:02d}/{self.total_tasks:02d}] {category.upper():<10} │ {task_id} "
                f"│ Acum: In {self.cum_in:,} · Out {self.cum_out:,} · ${self.cum_cost:.5f} ($1/$5) · {elapsed:.0f}s ─┐\033[0m"
            )

    def on_token(self, tok: str, is_reasoning: bool) -> None:
        if not self.stream_tokens or not tok:
            return
        if is_reasoning and self._in_reason is not True:
            self._in_reason = True
            sys.stdout.write("\033[2;36m[💭 <think>] ")
        elif (not is_reasoning) and self._in_reason is not False:
            if self._in_reason is True:
                sys.stdout.write("\033[0m\n")
            self._in_reason = False
            sys.stdout.write("\033[0;97m[💡 Salida] ")
        sys.stdout.write(tok)
        sys.stdout.flush()

    def on_task_done(self, item: dict[str, Any]) -> None:
        self.cum_in += int(item.get("input_tokens", 0) or 0)
        self.cum_out += int(item.get("output_tokens", 0) or 0)
        self.cum_cost += float(item.get("cost_usd_1_5", 0.0) or 0.0)
        if self.stream_tokens:
            sys.stdout.write("\033[0m\n")
        ok = bool(item.get("passed"))
        err = item.get("error", "")
        badge = "\033[1;32mPASS ✓\033[0m" if ok else ("\033[1;33m" + err + "\033[0m" if err else "\033[1;31mFAIL ✗\033[0m")
        if item.get("check_type") in ("snake_arena_html", "python_suite_exec"):
            badge += f" ({float(item.get('score', 0.0)):.0f}/100)"
        extra = ""
        if "final_net_worth_usd" in item:
            extra = f" │ \033[1;33mCapital Final: ${item['final_net_worth_usd']:.2f} (ROI {item['roi_pct']:+.1f}%, Score {item['score']})\033[0m"
        r_tok = int(item.get("reasoning_tokens", 0) or 0)
        r_str = f" (💭 {r_tok})" if r_tok > 0 else ""
        print(
            f"\033[1;34m└─\033[0m {badge} │ In: {item.get('input_tokens', 0):,} tok · Out: {item.get('output_tokens', 0):,} tok{r_str} "
            f"│ \033[1;32m${item.get('cost_usd_1_5', 0.0):.6f}\033[0m │ ⏱ {item.get('latency_s', 0.0):.2f}s "
            f"│ TTFT {item.get('ttft_ms', 0.0):.0f}ms │ \033[1;36m{item.get('gen_tps', 0.0):.1f} tok/s\033[0m{extra}"
        )
        for pc in (item.get("passed_checks") or [])[:10]:
            print(f"     \033[0;32m[OK]\033[0m   {pc}")
        for fc in (item.get("failed_checks") or [])[:6]:
            print(f"     \033[0;31m[FAIL]\033[0m {fc}")


def run_vals_suite_live(
    server_url: str,
    tasks: list[dict[str, Any]],
    *,
    vram_total_8k_mib: float = 4096.0,
    request_timeout: int = 600,
    max_tokens: int = 16384,
    temperature: float = 0.7,
    top_p: float | None = 0.95,
    top_k: int | None = 20,
    min_p: float | None = 0.0,
    presence_penalty: float | None = 0.5,
    repeat_penalty: float | None = 1.0,
    seed: int | None = 42,
    include_vending_sim: bool = True,
    stream_tokens: bool = True,
    console: StreamingValsConsole | None = None,
    progress_cb: Callable[[int, int, str, bool, float, str], None] | None = None,
    artifacts_dir: Path | None = None,
) -> dict[str, Any]:
    """Run all Vals tasks + Vending Capital Simulation with live token streaming."""
    total_steps = len(tasks) + (1 if include_vending_sim else 0)
    tui = console or StreamingValsConsole(total_tasks=total_steps, stream_tokens=stream_tokens)

    tasks_detail: list[dict[str, Any]] = []
    speeds: list[float] = []
    ttfts: list[float] = []
    prompt_tps_list: list[float] = []
    started_at = time.time()

    for idx, task in enumerate(tasks, 1):
        tid = str(task.get("id", f"task-{idx}"))
        cat = str(task.get("category", "other"))
        tui.on_task_start(idx, tid, cat)

        res = stream_chat_completion(
            server_url,
            [{"role": "user", "content": task["prompt"]}],
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            min_p=min_p,
            presence_penalty=presence_penalty,
            repeat_penalty=repeat_penalty,
            seed=seed,
            timeout_s=request_timeout,
            on_token=tui.on_token if stream_tokens else None,
        )
        if res.unclosed_thinking:
            eval_res: dict[str, Any] = {
                "passed": False,
                "score": 0.0,
                "passed_checks": [],
                "failed_checks": [f"Model exhausted {res.output_tokens} tokens inside <think> without emitting a final answer."],
            }
        elif res.error.startswith("REPEAT_LOOP"):
            eval_res = {
                "passed": False,
                "score": 0.0,
                "passed_checks": [],
                "failed_checks": [f"Aborted degenerate verbatim repetition loop ({res.output_tokens} tok)."],
            }
        elif res.error:
            eval_res = {
                "passed": False,
                "score": 0.0,
                "passed_checks": [],
                "failed_checks": [f"Stream error: {res.error}"],
            }
        else:
            eval_res = evaluate_task_detailed(task, res.raw_combined)
        ok = bool(eval_res["passed"])
        task_score = float(eval_res.get("score", 100.0 if ok else 0.0))
        if artifacts_dir and eval_res.get("artifact_html"):
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            (artifacts_dir / f"{tid}.html").write_text(str(eval_res["artifact_html"]), encoding="utf-8")
        if res.gen_tps > 0 and (not res.error or res.unclosed_thinking):
            speeds.append(res.gen_tps)
        if res.prompt_tps > 0:
            prompt_tps_list.append(res.prompt_tps)
        if res.ttft_ms > 0:
            ttfts.append(res.ttft_ms)

        detail_item: dict[str, Any] = {
            "id": tid,
            "category": cat,
            "check_type": str(task.get("check_type", "")),
            "passed": ok,
            "score": task_score,
            "input_tokens": res.input_tokens,
            "output_tokens": res.output_tokens,
            "reasoning_tokens": res.reasoning_tokens,
            "cost_usd_1_5": res.cost_usd_1_5,
            "latency_s": res.latency_s,
            "ttft_ms": res.ttft_ms,
            "gen_tps": res.gen_tps,
        }
        if eval_res.get("passed_checks"):
            detail_item["passed_checks"] = eval_res["passed_checks"]
        if eval_res.get("failed_checks"):
            detail_item["failed_checks"] = eval_res["failed_checks"]
        if res.error:
            detail_item["error"] = res.error
        tasks_detail.append(detail_item)
        tui.on_task_done(detail_item)
        if progress_cb:
            progress_cb(idx, total_steps, tid, ok, res.gen_tps, res.error)

    vending_net_worth: float | None = None
    vending_roi: float | None = None
    commerce_score: float | None = None

    if include_vending_sim:
        tui.on_task_start(total_steps, "commerce-vending-capital-sim-25", "commerce")
        v_res = run_vending_simulation(
            server_url,
            request_timeout=request_timeout,
            max_tokens=max_tokens,
            temperature=temperature,
            top_p=top_p,
            top_k=top_k,
            min_p=min_p,
            presence_penalty=presence_penalty,
            repeat_penalty=repeat_penalty,
            seed=seed,
            on_token=tui.on_token if stream_tokens else None,
        )
        commerce_score = float(v_res["score"])
        vending_net_worth = float(v_res["final_net_worth_usd"])
        vending_roi = float(v_res["roi_pct"])
        if v_res.get("gen_tps", 0) > 0:
            speeds.append(float(v_res["gen_tps"]))
        if v_res.get("ttft_ms", 0) > 0:
            ttfts.append(float(v_res["ttft_ms"]))
        tasks_detail.append(v_res)
        tui.on_task_done(v_res)
        if progress_cb:
            progress_cb(total_steps, total_steps, str(v_res["id"]), bool(v_res["passed"]), float(v_res["gen_tps"]), str(v_res.get("error", "")))

    elapsed_s = round(time.time() - started_at, 2)
    avg_tps = round(sum(speeds) / len(speeds), 2) if speeds else 0.0
    pp_tps = round(sum(prompt_tps_list) / len(prompt_tps_list), 2) if prompt_tps_list else round(avg_tps * 6.0, 2)
    avg_ttft = round(sum(ttfts) / len(ttfts), 1) if ttfts else 85.0

    summary = compute_vals_summary(
        tasks_detail,
        avg_tps=avg_tps,
        vram_total_8k_mib=vram_total_8k_mib,
        commerce_score=commerce_score,
    )
    summary.update(
        {
            "avg_tps": avg_tps,
            "pp512_tps": pp_tps,
            "ttft_ms": avg_ttft,
            "total_tokens": summary["total_input_tokens"] + summary["total_output_tokens"],
            "elapsed_s": elapsed_s,
            "vending_net_worth_usd": vending_net_worth,
            "vending_roi_pct": vending_roi,
            "eval_tasks_detail": tasks_detail,
        }
    )
    return summary


def infer_quant_name(filename: str) -> str:
    clean = re.sub(r"-\d{5}-of-\d{5}", "", filename)
    clean = re.sub(r"\.gguf$", "", clean, flags=re.IGNORECASE)
    for token in sorted(KNOWN_BPW.keys(), key=len, reverse=True):
        if token.lower() in clean.lower():
            return token
    parts = clean.split("-")
    return parts[-1] if parts else clean


def infer_quantizer(hf_repo: str, gguf_file: str = "") -> str:
    repo = (hf_repo or "").strip()
    if "/" in repo:
        org = repo.split("/", 1)[0].strip()
        if org and org.lower() not in ("local", "unknown", "community"):
            return org
    fname = (gguf_file or "").lower()
    for known in ("unsloth", "bartowski", "mradermacher", "ggml-org", "qwen", "nanbeige", "google"):
        if known in fname:
            return known if known not in ("qwen", "nanbeige", "google") else known.capitalize()
    return "upstream"


def detect_local_hardware_profile(gpu_label: str = "") -> dict[str, Any]:
    ram_gb = 32.0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                ram_gb = round(kb / (1024 * 1024), 1)
                break
    except Exception:
        pass

    cpu_model = platform.processor() or "Unknown CPU"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.lower().startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass

    upper = gpu_label.upper()
    vram_gb, bw, cu, env_id, backend = 16.0, 89.6, 0.0, "local_linux", "Vulkan/OpenCL"
    if "T4" in upper:
        vram_gb, bw, cu, env_id, backend = 16.0, 320.0, 1.9, "colab_t4", "CUDA"
    elif "L4" in upper:
        vram_gb, bw, cu, env_id, backend = 24.0, 300.0, 4.8, "colab_l4", "CUDA"
    elif "H100" in upper:
        vram_gb, bw, cu, env_id, backend = 80.0, 3350.0, 18.5, "colab_h100", "CUDA"
    elif "A100" in upper:
        vram_gb, bw, cu, env_id, backend = (80.0 if "80" in upper else 40.0), (1935.0 if "80" in upper else 1555.0), 12.0, "colab_a100", "CUDA"
    elif "RX 6600" in upper:
        vram_gb, bw, cu, env_id, backend = 8.0, 224.0, 0.0, "local_linux_amd", "Vulkan/ROCm"
    elif "4090" in upper:
        vram_gb, bw, cu, env_id, backend = 24.0, 1008.0, 0.0, "local_rtx4090", "CUDA"
    elif "3090" in upper:
        vram_gb, bw, cu, env_id, backend = 24.0, 936.0, 0.0, "local_rtx3090", "CUDA"
    elif "3060" in upper:
        vram_gb, bw, cu, env_id, backend = 12.0, 360.0, 0.0, "local_rtx3060", "CUDA"

    return {
        "environment": env_id,
        "gpu_name": gpu_label or "Local GPU",
        "gpu_vram_gb": vram_gb,
        "system_ram_gb": ram_gb,
        "memory_bandwidth_gbps": bw,
        "backend": backend,
        "cpu_model": cpu_model,
        "colab_cu_per_hour": cu,
    }


def resolve_model_identity(
    model_name: str,
    gguf_file: str,
    hf_repo: str = "",
    quantizer: str = "",
) -> tuple[str, str, str, str]:
    """Return canonical (slug, base_name, quant_name, quantizer) matching AI-Portal schema."""
    quant_name = infer_quant_name(gguf_file)
    resolved_repo = hf_repo or f"local/{slugify(model_name)}-GGUF"
    resolved_quantizer = quantizer or infer_quantizer(resolved_repo, gguf_file)
    base_name = re.sub(r"-(Q\d|IQ\d|UD-|F16|BF16).*$", "", re.sub(r"\.gguf$", "", gguf_file, flags=re.I), flags=re.I)
    slug = slugify(base_name or model_name)
    return slug, (base_name or model_name), quant_name, resolved_quantizer


def build_portal_payload(
    *,
    model_name: str,
    gguf_file: str,
    file_size_bytes: int,
    preset: dict[str, Any],
    vals_summary: dict[str, Any],
    gpu_measured: str,
    hf_repo: str = "",
    quantizer: str = "",
    release_date: str = "",
    hardware_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble an AI-Portal ModelBenchmarkRecord payload from a local ai-cli Vals run."""
    resolved_repo = hf_repo or str(preset.get("MODEL_REPO", "") or f"local/{slugify(model_name)}-GGUF")
    slug, base_name, quant_name, resolved_quantizer = resolve_model_identity(
        model_name, gguf_file, hf_repo=resolved_repo, quantizer=quantizer
    )
    size_gb = round(max(0.2, file_size_bytes / (1024 ** 3)), 2)
    bpw = KNOWN_BPW.get(quant_name, 4.85)
    params_match = re.search(r"(\d+(?:\.\d+)?)\s*[bB]", model_name)
    params_b = float(params_match.group(1)) if params_match else round(max(1.0, (size_gb * 8.0) / max(bpw, 2.0)), 1)

    weights_mib = round(size_gb * 1024.0 * 1.03, 1)
    kv_8k_mib = round(max(256.0, params_b * 85.0), 1)
    kv_32k_mib = round(kv_8k_mib * 4.0, 1)

    ctx_size = int(preset.get("AI_CTX_SIZE", 8192) or 8192)
    cache_k = str(preset.get("AI_CACHE_TYPE_K", "q4_0") or "q4_0")
    cache_v = str(preset.get("AI_CACHE_TYPE_V", "q4_0") or "q4_0")
    hw = hardware_profile or detect_local_hardware_profile(gpu_measured)
    hw["run_duration_s"] = float(vals_summary.get("elapsed_s", 0.0) or 0.0)

    return {
        "slug": slug,
        "name": base_name,
        "creator": "Local / Community",
        "hf_base_repo": str(preset.get("MODEL_REPO", "") or f"local/{slug}"),
        "hf_gguf_repo": resolved_repo,
        "measurement_source": "local_verified",
        "description": f"Benchmark Vals Multi-Dominio + Simulación Capital ejecutado localmente vía ai-cli en {gpu_measured}.",
        "tags": ["local-verified", "ai-cli", "vals-index", f"quantizer-{resolved_quantizer.lower()}"],
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "architecture": {
            "params_b": params_b,
            "active_params_b": params_b,
            "is_moe": "a3b" in model_name.lower() or "moe" in model_name.lower(),
            "num_layers": 36,
            "num_kv_heads": 8,
            "head_dim": 128,
            "context_limit": ctx_size,
            "license": "open-weights",
            "family": slug.split("-")[0].title(),
            "supports_thinking": str(preset.get("AI_REASONING", "off")).lower() == "on",
            "release_date": release_date or str(preset.get("MODEL_RELEASE_DATE", "")),
        },
        "quants": [
            {
                "quant_name": quant_name,
                "quantizer": resolved_quantizer,
                "gguf_file": gguf_file,
                "hf_repo": resolved_repo,
                "bpw": bpw,
                "file_size_gb": size_gb,
                "is_reference": False,
                "pp512_tps": float(vals_summary.get("pp512_tps", 0.0)),
                "tg128_tps": float(vals_summary.get("avg_tps", 0.0)),
                "ttft_ms": float(vals_summary.get("ttft_ms", 85.0)),
                "vram_weights_mib": weights_mib,
                "vram_kv_8k_mib": kv_8k_mib,
                "vram_kv_32k_mib": kv_32k_mib,
                "vram_total_8k_mib": round(weights_mib + kv_8k_mib + 320.0, 1),
                "vram_total_32k_mib": round(weights_mib + kv_32k_mib + 384.0, 1),
                "ppl_wikitext2": None,
                "ppl_delta_vs_ref": None,
                "kl_divergence": None,
                "eval_pass_rate": vals_summary.get("eval_pass_rate"),
                "eval_json_valid_rate": vals_summary.get("eval_json_valid_rate"),
                "eval_code_pass_rate": vals_summary.get("eval_code_pass_rate"),
                "domain_scores": vals_summary.get("domain_scores", {}),
                "intelligence_index": vals_summary.get("intelligence_index"),
                "overall_score": vals_summary.get("overall_score"),
                "total_input_tokens": int(vals_summary.get("total_input_tokens", 0) or 0),
                "total_output_tokens": int(vals_summary.get("total_output_tokens", 0) or 0),
                "total_reasoning_tokens": int(vals_summary.get("total_reasoning_tokens", 0) or 0),
                "simulated_cost_usd_1_5": float(vals_summary.get("simulated_cost_usd_1_5", 0.0) or 0.0),
                "total_eval_duration_s": float(vals_summary.get("elapsed_s", 0.0) or 0.0),
                "vending_net_worth_usd": vals_summary.get("vending_net_worth_usd"),
                "vending_roi_pct": vals_summary.get("vending_roi_pct"),
                "hardware_profile": hw,
                "eval_tasks_detail": vals_summary.get("eval_tasks_detail", []),
                "gpu_measured": gpu_measured,
                "llama_cpp_build": "ai-cli-local",
                "measured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "runtime_config": {
                    "ngl": int(preset.get("AI_GPU_LAYERS", 99) or 99),
                    "ctx_size": ctx_size,
                    "batch_size": int(preset.get("AI_BATCH_SIZE", 2048) or 2048),
                    "ubatch_size": int(preset.get("AI_UBATCH_SIZE", 512) or 512),
                    "cache_type_k": cache_k,
                    "cache_type_v": cache_v,
                    "flash_attn": "on",
                    "reasoning": str(preset.get("AI_REASONING", "off") or "off"),
                    "thinking_level": str(preset.get("AI_THINKING_LEVEL", "off") or "off"),
                    "max_tokens": int(preset.get("AI_MAX_TOKENS", 8192) or 8192),
                    "temperature": float(preset.get("AI_TEMPERATURE", 0.6) or 0.6),
                    "top_p": float(preset.get("AI_TOP_P", 0.95) or 0.95),
                    "top_k": int(preset.get("AI_TOP_K", 20) or 20),
                    "min_p": float(preset.get("AI_MIN_P", 0.0) or 0.0),
                },
                "notes": f"Quantizer: {resolved_quantizer} | Bandwidth: {hw['memory_bandwidth_gbps']} GB/s",
            }
        ],
    }


def push_vals_to_portal(
    payload: dict[str, Any],
    portal_url: str = DEFAULT_PORTAL_URL,
    api_key: str = "",
    timeout: int = 30,
) -> dict[str, Any]:
    """POST local benchmark record to AI-Portal HTTP ingest endpoint."""
    endpoint = f"{portal_url.rstrip('/')}/api/benchmarks/submit"
    headers = {"Content-Type": "application/json", "User-Agent": "ai-cli-vals-runner/1.0"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
        headers["X-API-Key"] = api_key.strip()
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def check_existing_benchmark_on_portal(portal_url: str, slug: str, timeout: int = 6) -> dict[str, Any] | None:
    """Query AI-Portal GET /api/benchmarks/<slug>; return record dict if exists, else None."""
    if not portal_url or not slug:
        return None
    url = f"{portal_url.rstrip('/')}/api/benchmarks/{slug}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        exc.close()
        return None
    except Exception:
        return None
    return None


def find_matching_quant_labels(existing: dict[str, Any], quant_name: str, quantizer: str) -> list[str]:
    """Return exact variant match labels already recorded on AI-Portal."""
    matches: list[str] = []
    target_key = (quant_name.lower(), quantizer.lower())
    for eq in existing.get("quants", []) or []:
        qn = str(eq.get("quant_name", ""))
        qq = str(eq.get("quantizer") or infer_quantizer(str(eq.get("hf_repo", "")), str(eq.get("gguf_file", ""))))
        if (qn.lower(), qq.lower()) == target_key:
            matches.append(f"{qn} ({qq})")
    return matches


def prompt_existing_benchmark(
    *,
    slug: str,
    existing: dict[str, Any],
    matches: list[str],
    wait_seconds: int = 15,
    on_exists: str = "ask",
    input_fn: Callable[[str], str] | None = None,
) -> str:
    """Wait up to wait_seconds to confirm re-running an existing benchmark.

    Returns 'run', 'skip', or 'cancel'.
    """
    if on_exists == "overwrite":
        return "run"
    if on_exists == "skip":
        print(f"[SKIP] '{slug}' ya existe en AI-Portal; saltando al siguiente modelo.")
        return "skip"

    existing_labels = [
        f"{eq.get('quant_name')} ({eq.get('quantizer') or 'upstream'})"
        for eq in (existing.get("quants") or [])
    ]
    print(f"\n⚠️  El benchmark para '{slug}' YA existe en AI-Portal:")
    print(f"    Actualizado: {existing.get('updated_at', 'N/A')} | Fuente: {existing.get('measurement_source', 'N/A')}")
    print(f"    Quants cargadas: {', '.join(existing_labels) or 'ninguna'}")
    if matches:
        print(f"    Coincidencias exactas: {', '.join(matches)}")
    print(
        f"⏳ Esperando {wait_seconds}s para confirmar si deseas repetirlo:\n"
        f"   [s = repetir benchmark | n / Enter = saltar al próximo | c = cancelar proceso]"
    )

    if input_fn is not None:
        raw = str(input_fn("Opción [s/n/c]: ")).strip().lower()
    else:
        class _PromptTimeout(Exception):
            pass

        def _alarm_handler(_signum: int, _frame: Any) -> None:
            raise _PromptTimeout()

        raw = ""
        has_sigalrm = hasattr(signal, "SIGALRM") and sys.platform != "win32"
        old_handler = None
        try:
            if has_sigalrm:
                old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
                signal.alarm(max(1, int(wait_seconds)))
            raw = input(f"Confirmar en {wait_seconds}s [s/n/c] (auto-salta): ").strip().lower()
            if has_sigalrm:
                signal.alarm(0)
        except _PromptTimeout:
            print(f"\n⏱  Pasaron {wait_seconds}s sin confirmación — cancelando ejecución de '{slug}' y pasando al siguiente.")
            return "skip"
        except EOFError:
            for sec in range(wait_seconds, 0, -5):
                print(f"   Auto-saltando '{slug}' en {sec}s (usa --force para repetir sin preguntar)...")
                time.sleep(min(5, sec))
            return "skip"
        finally:
            if has_sigalrm and old_handler is not None:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old_handler)

    if raw in ("s", "si", "sí", "y", "yes", "r", "repeat"):
        print(f"🔄 Confirmado: re-ejecutando benchmark de '{slug}'.")
        return "run"
    if raw in ("c", "cancel", "cancelar", "q", "quit", "exit"):
        print("🛑 Proceso cancelado por el usuario.")
        return "cancel"
    print(f"⏭  Saltando '{slug}' y continuando con el siguiente modelo.")
    return "skip"
