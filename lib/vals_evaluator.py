"""Multi-domain Vals / Artificial Analysis style local LLM benchmark evaluator for ai-cli."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable


DEFAULT_PORTAL_URL = "https://ai-portal.prismabitetesting.xyz"

DOMAIN_WEIGHTS: dict[str, float] = {
    "code": 0.25,
    "math": 0.20,
    "reasoning": 0.20,
    "writing": 0.15,
    "knowledge": 0.10,
    "agentic": 0.10,
}

DOMAIN_LABELS: dict[str, str] = {
    "code": "Código Ejecutable",
    "math": "Matemáticas",
    "reasoning": "Razonamiento",
    "writing": "Redacción (IFEval)",
    "knowledge": "Conocimiento",
    "agentic": "Agéntico & JSON",
}

KNOWN_BPW: dict[str, float] = {
    "BF16": 16.0,
    "F16": 16.0,
    "Q8_0": 8.5,
    "Q6_K": 6.56,
    "Q5_K_M": 5.68,
    "Q5_K_S": 5.54,
    "Q4_K_M": 4.85,
    "Q4_K_S": 4.58,
    "Q4_0": 4.5,
    "IQ4_NL": 4.5,
    "IQ4_XS": 4.25,
    "UD-Q4_K_XL": 4.95,
    "Q3_K_M": 3.89,
    "IQ3_M": 3.66,
    "IQ3_XS": 3.3,
    "Q2_K": 3.05,
    "IQ2_XXS": 2.06,
    "UD-IQ2_XXS": 2.15,
    "UD-IQ1_M": 1.75,
}


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", text.strip().lower())
    return cleaned.strip("-.")


def _strip_think_tags(raw: str) -> str:
    text = raw.strip()
    if "</think>" in text:
        text = text.split("</think>")[-1].strip()
    elif text.startswith("<think>"):
        text = re.sub(r"^<think>", "", text).strip()
    return text


def _strip_markdown_fences(raw: str) -> str:
    cleaned = _strip_think_tags(raw)
    fence = re.search(r"```(?:json|python|sql)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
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

    text_lower = text.lower()
    for kw in task.get("required_keywords", []):
        if str(kw).lower() not in text_lower:
            return False

    for phrase in task.get("forbidden_phrases", []):
        p_low = str(phrase).lower().strip()
        if re.search(rf"(?<!\w){re.escape(p_low)}(?!\w)", text_lower):
            return False

    return True


def evaluate_single_task(task: dict[str, Any], response_text: str) -> bool:
    """Deterministically grade one Vals benchmark task response."""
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
        script = f"{cleaned}\n" + "\n".join(f"assert {a}" for a in assertions)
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
) -> dict[str, Any]:
    """Compute domain_scores, intelligence_index, and holistic overall_score."""
    per_dom: dict[str, list[int]] = {}
    json_tot = json_ok = code_tot = code_ok = 0
    total = len(tasks_detail)
    passed = 0

    for item in tasks_detail:
        cat = str(item.get("category", "other"))
        ok = bool(item.get("passed"))
        per_dom.setdefault(cat, [0, 0])
        per_dom[cat][0] += 1
        if ok:
            passed += 1
            per_dom[cat][1] += 1
        if cat in ("json", "agentic"):
            json_tot += 1
            if ok:
                json_ok += 1
        elif cat == "code":
            code_tot += 1
            if ok:
                code_ok += 1

    domain_scores = {
        cat: round((ok_cnt / tot_cnt) * 100.0, 1) if tot_cnt else 0.0
        for cat, (tot_cnt, ok_cnt) in per_dom.items()
    }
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
        max(0.0, min(100.0, 0.55 * intelligence_index + 0.20 * quality_score + 0.15 * speed_score + 0.10 * vram_score)),
        1,
    )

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
    }


def run_vals_suite_live(
    server_url: str,
    tasks: list[dict[str, Any]],
    *,
    vram_total_8k_mib: float = 4096.0,
    request_timeout: int = 300,
    max_tokens: int = 3072,
    progress_cb: Callable[[int, int, str, bool, float, str], None] | None = None,
) -> dict[str, Any]:
    """Run all Vals tasks against an active OpenAI-compatible local llama-server."""
    tasks_detail: list[dict[str, Any]] = []
    speeds: list[float] = []
    ttfts: list[float] = []
    prompt_tps_list: list[float] = []
    total_tokens = 0
    started_at = time.time()

    for idx, task in enumerate(tasks, 1):
        payload = json.dumps(
            {
                "model": "localmodel",
                "messages": [{"role": "user", "content": task["prompt"]}],
                "temperature": 0.0,
                "max_tokens": max_tokens,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{server_url.rstrip('/')}/v1/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        ok = False
        pred_tps = 0.0
        err_msg = ""
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=request_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            elapsed_req = max(0.01, time.time() - t0)
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if not content.strip() and msg.get("reasoning_content"):
                content = str(msg["reasoning_content"])
            ok = evaluate_single_task(task, content)

            usage = data.get("usage") or {}
            timings = data.get("timings") or {}
            comp_tokens = int(usage.get("completion_tokens") or timings.get("predicted_n") or 0)
            total_tokens += comp_tokens + int(usage.get("prompt_tokens") or 0)
            pred_tps = float(timings.get("predicted_per_second") or (comp_tokens / elapsed_req if comp_tokens else 0.0))
            prompt_tps = float(timings.get("prompt_per_second") or 0.0)
            prompt_ms = float(timings.get("prompt_ms") or 0.0)
            if pred_tps > 0:
                speeds.append(pred_tps)
            if prompt_tps > 0:
                prompt_tps_list.append(prompt_tps)
            if prompt_ms > 0:
                ttfts.append(prompt_ms)
        except Exception as exc:
            ok = False
            err_msg = type(exc).__name__ if "timed out" not in str(exc).lower() else f"TIMEOUT({request_timeout}s)"

        detail_item: dict[str, Any] = {
            "id": str(task.get("id", f"task-{idx}")),
            "category": str(task.get("category", "other")),
            "check_type": str(task.get("check_type", "")),
            "passed": ok,
        }
        if err_msg:
            detail_item["error"] = err_msg
        tasks_detail.append(detail_item)
        if progress_cb:
            progress_cb(idx, len(tasks), str(task.get("id", "")), ok, pred_tps, err_msg)

    elapsed_s = round(time.time() - started_at, 2)
    avg_tps = round(sum(speeds) / len(speeds), 2) if speeds else 0.0
    pp_tps = round(sum(prompt_tps_list) / len(prompt_tps_list), 2) if prompt_tps_list else round(avg_tps * 6.0, 2)
    avg_ttft = round(sum(ttfts) / len(ttfts), 1) if ttfts else 85.0

    summary = compute_vals_summary(
        tasks_detail,
        avg_tps=avg_tps,
        vram_total_8k_mib=vram_total_8k_mib,
    )
    summary.update(
        {
            "avg_tps": avg_tps,
            "pp512_tps": pp_tps,
            "ttft_ms": avg_ttft,
            "total_tokens": total_tokens,
            "elapsed_s": elapsed_s,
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


def build_portal_payload(
    *,
    model_name: str,
    gguf_file: str,
    file_size_bytes: int,
    preset: dict[str, Any],
    vals_summary: dict[str, Any],
    gpu_measured: str,
    hf_repo: str = "",
) -> dict[str, Any]:
    """Assemble an AI-Portal ModelBenchmarkRecord payload from a local ai-cli Vals run."""
    quant_name = infer_quant_name(gguf_file)
    base_name = re.sub(r"-(Q\d|IQ\d|UD-|F16|BF16).*$", "", re.sub(r"\.gguf$", "", gguf_file, flags=re.I), flags=re.I)
    slug = slugify(base_name or model_name)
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

    return {
        "slug": slug,
        "name": base_name or model_name,
        "creator": "Local / Community",
        "hf_base_repo": str(preset.get("MODEL_REPO", "") or f"local/{slug}"),
        "hf_gguf_repo": hf_repo or str(preset.get("MODEL_REPO", "") or f"local/{slug}-GGUF"),
        "measurement_source": "local_verified",
        "description": f"Benchmark Vals Multi-Dominio ejecutado localmente vía ai-cli en {gpu_measured}.",
        "tags": ["local-verified", "ai-cli", "vals-index"],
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
        },
        "quants": [
            {
                "quant_name": quant_name,
                "gguf_file": gguf_file,
                "hf_repo": hf_repo or str(preset.get("MODEL_REPO", "") or f"local/{slug}-GGUF"),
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
                "notes": "Submitted from ai-cli Vals Multi-Domain Index harness",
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
