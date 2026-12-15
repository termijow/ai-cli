#!/usr/bin/env python3
# ==============================================================================
# AI-CLI ARENA: LLM TOURNAMENT & LOOP ENGINEERING HARNESS
# ==============================================================================
import os
import sys
import json
import queue
import shutil
import time
import re
import threading
import urllib.request
import urllib.error
import subprocess
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path


# Configurar encoding UTF-8 en terminales de Windows
try:
    if sys.platform == "win32":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


# Garantizar que Node.js, npm y herramientas de usuario estén en el PATH
curr_path = os.environ.get("PATH", "")
if sys.platform == "win32":
    node_dir = r"C:\Program Files\nodejs"
    npm_dir = r"C:\Users\USUARIO\AppData\Roaming\npm"
    if node_dir not in curr_path:
        os.environ["PATH"] = f"{node_dir};{npm_dir};{curr_path}"
else:
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in curr_path.split(os.pathsep):
        os.environ["PATH"] = f"{local_bin}{os.pathsep}{curr_path}"


# Configuración y Rutas
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(PROJECT_ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "lib"))
from gguf_utils import (
    get_split_group_size_bytes,
    is_auxiliary_gguf,
    is_secondary_split_gguf,
    split_base_stem,
)
from savings_tracker import (
    parse_pi_session_file,
    record_session_delta,
    record_usage,
    sync_all_sessions,
)
from snake_verifier import evaluate_snake_html
from vals_evaluator import (
    DEFAULT_PORTAL_URL,
    DOMAIN_LABELS,
    StreamingValsConsole,
    build_portal_payload,
    check_existing_benchmark_on_portal,
    detect_local_hardware_profile,
    find_matching_quant_labels,
    infer_quantizer,
    prompt_existing_benchmark,
    push_vals_to_portal,
    resolve_model_identity,
    run_vals_suite_live,
)

MODELS_DIR = PROJECT_ROOT / "models"
PRESETS_DIR = PROJECT_ROOT / "presets"
VALS_SUITE_FILE = PROJECT_ROOT / "benchmarks" / "vals_suite.json"
VALS_RESULTS_DIR = PROJECT_ROOT / "benchmarks" / "vals_results"
ARENA_TRACK = "v2"
RESULTS_DIR = PROJECT_ROOT / "benchmarks" / "arena_v2"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)


def load_dotenv_defaults(env_path: Path) -> None:
    """Load key=value defaults from .env without overriding explicit environment variables."""
    if not env_path.is_file():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                os.environ.setdefault(k, v)
    except Exception:
        pass


load_dotenv_defaults(PROJECT_ROOT / ".env")


def set_arena_track(track: str) -> None:
    global ARENA_TRACK, RESULTS_DIR, USER_RATINGS_FILE
    norm = "v1" if str(track).strip().lower() == "v1" else "v2"
    ARENA_TRACK = norm
    RESULTS_DIR = PROJECT_ROOT / "benchmarks" / ("arena" if norm == "v1" else "arena_v2")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    USER_RATINGS_FILE = RESULTS_DIR / "user_ratings.json"


def resolve_llama_bin(is_prism=False):
    import shutil
    env_llama = os.environ.get("LLAMA_PATH")
    if env_llama and Path(env_llama).is_file():
        return Path(env_llama)
    bin_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    if is_prism:
        for p in [
            PROJECT_ROOT / "llama-prism" / bin_name,
            Path.home() / "llama.cpp" / "llama-prism" / bin_name,
        ]:
            if p.is_file():
                return p
    candidates = [
        PROJECT_ROOT / "llama-bin" / bin_name,
        Path.home() / "llama.cpp" / "build" / "bin" / bin_name,
        Path.home() / "llama.cpp" / bin_name,
    ]
    for c in candidates:
        if c.is_file():
            return c
    found = shutil.which("llama-server") or shutil.which("llama-server.exe")
    if found:
        return Path(found)
    return candidates[0]

LLAMA_BIN = resolve_llama_bin(is_prism=False)
LLAMA_PRISM = resolve_llama_bin(is_prism=True)


# Reglas del Torneo Estandarizado
STANDARD_THINKING_BUDGET = 8192
STANDARD_MAX_TOKENS = 16384
MAX_TEST_TOKEN_BUDGET = int(os.environ.get("AI_ARENA_TOKEN_BUDGET", "0") or 0)  # 0 = Ilimitado (estilo TUI)
MIN_ARENA_CTX_SIZE = 32768


@dataclass
class StreamResult:
    """Resultado tipado y uniforme de una consulta en streaming."""
    output: str | None
    completion_tokens: int = 0
    prompt_tokens: int = 0
    tok_sec: float = 0.0
    elapsed_s: float = 0.0
    thought_tokens: int = 0
    code_tokens: int = 0
    loop_detected: bool = False
    loop_reason: str = ""
    error: str = ""


BENCHMARK_PROMPT = """Eres un ingeniero de software senior y desarrollador experto en videojuegos web.
Tu tarea es programar un juego arcade retro Snake (la viborita) en un ÚNICO archivo HTML autocontenido (HTML + CSS embebido + JavaScript sin dependencias externas).


Requisitos obligatorios:
1. Gráficos en Canvas 2D con estética retro cyberpunk o arcade oscura (colores neón, rejilla tenue, serpiente con gradiente/brillo).
2. Bucle de juego fluido a velocidad constante (10-14 ticks por segundo con requestAnimationFrame o delta time).
3. Controles: Teclado (Flechas y WASD) y controles táctiles en pantalla (D-Pad táctil responsivo para móvil con eventos touchstart/touchend).
4. Mecánicas: Sistema de puntuación actual y récord (High Score) persistido en localStorage.
5. Efectos: Efecto de partículas cuando come manzana, vibración/screen shake ligero al morir, y sonidos sintetizados con la Web Audio API (sin audios externos ni librerías).
6. Pantalla de Game Over con botón de reinicio y botón de pausa.
7. Cero placeholders, cero comentarios como '// el resto aquí'. Entrega el código 100% completo y funcional listo para abrir en el navegador.


Formato de salida obligatorio:
1. En tu espacio de razonamiento (thinking), analiza y planifica cada componente del juego.
2. Concluye tu pensamiento formalmente cerrando con </think>.
3. Entrega únicamente el bloque con el código del archivo HTML completo dentro de ```html ... ```.
"""


def colorize(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def c_blue(t): return colorize(t, "1;34")
def c_green(t): return colorize(t, "1;32")
def c_yellow(t): return colorize(t, "1;33")
def c_cyan(t): return colorize(t, "1;36")
def c_red(t): return colorize(t, "1;31")
def c_bold(t): return colorize(t, "1")


def is_draft_or_auxiliary(filename):
    return is_auxiliary_gguf(filename) or is_secondary_split_gguf(filename)


def find_available_models():
    found = []
    seen = set()
    search_dirs = [MODELS_DIR]
    if (Path.home() / "models").exists():
        search_dirs.append(Path.home() / "models")
    for d in search_dirs:
        if not d.exists():
            continue
        for f in d.rglob("*.gguf"):
            if is_draft_or_auxiliary(f.name):
                continue
            if f.name in seen:
                continue
            seen.add(f.name)
            found.append(f)
    return sorted(found, key=lambda x: x.name)


USER_RATINGS_FILE = RESULTS_DIR / "user_ratings.json"


def get_model_benchmark_info(model_path):
    stem = split_base_stem(model_path.name)
    target_dir = RESULTS_DIR / stem
    if not target_dir.exists():
        for d in RESULTS_DIR.iterdir():
            if d.is_dir() and d.name.lower() == stem.lower():
                target_dir = d
                break
    
    snake_file = target_dir / "snake.html" if target_dir.exists() else None


    # Load user rating from user_ratings.json
    user_ratings = {}
    if USER_RATINGS_FILE.exists():
        try:
            user_ratings = json.loads(USER_RATINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass


    m_key = stem.lower()
    matched_rating = None
    for k, v in user_ratings.items():
        if k == m_key or k in m_key or m_key in k:
            matched_rating = v
            break


    stars = matched_rating.get("stars", 0) if matched_rating else 0
    playable = matched_rating.get("playable", None) if matched_rating else None
    user_review = matched_rating.get("user_review", "") if matched_rating else ""


    if snake_file and snake_file.exists():
        stats_file = target_dir / "stats.json"
        stats = {}
        if stats_file.exists():
            try:
                stats = json.loads(stats_file.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                pass
        return {
            "has_benchmark": True,
            "score": stats.get("score"),
            "speed": stats.get("speed"),
            "iterations": stats.get("iterations"),
            "tokens": stats.get("tokens"),
            "time_s": stats.get("time_s"),
            "disqualified": bool(stats.get("disqualified", False)),
            "disqualified_reason": stats.get("disqualified_reason", ""),
            "stars": stars,
            "playable": playable,
            "user_review": user_review,
            "folder": target_dir.name
        }
    return {
        "has_benchmark": False,
        "stars": stars,
        "playable": playable,
        "user_review": user_review
    }


_ACTIVE_LOG_HANDLE = None


def kill_server():
    global _ACTIVE_LOG_HANDLE
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/IM", "llama-server.exe"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.run(["pkill", "-f", "llama-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if _ACTIVE_LOG_HANDLE is not None:
        try:
            _ACTIVE_LOG_HANDLE.close()
        except Exception:
            pass
        _ACTIVE_LOG_HANDLE = None
    time.sleep(1)


def extract_server_error_snippet(log_text, tail_lines=5):
    """Extract error-level and root-cause failure lines before tail context."""
    lines = [l.strip() for l in log_text.splitlines() if l.strip()]
    if not lines:
        return "Proceso terminado con código de error."
    keywords = ("unknown model", "error loading", "failed to", "out of memory", "unsupported", "invalid ", "error:")
    selected = []
    seen = set()
    for l in lines:
        low = l.lower()
        is_err_level = " E " in l or low.startswith("error")
        if is_err_level or any(k in low for k in keywords):
            if l not in seen:
                selected.append(l)
                seen.add(l)
    for l in lines[-tail_lines:]:
        if l not in seen:
            selected.append(l)
            seen.add(l)
    return "\n   ".join(selected[:10])


def wait_for_server(proc=None, port=1234, timeout=75):
    start = time.time()
    url = f"http://127.0.0.1:{port}/health"
    log_file = PROJECT_ROOT / "llama-server.log"
    while time.time() - start < timeout:
        if proc and proc.poll() is not None:
            err_snippet = "Proceso terminado con código de error."
            if log_file.exists():
                try:
                    err_snippet = extract_server_error_snippet(
                        log_file.read_text(encoding="utf-8", errors="ignore")
                    )
                except Exception:
                    pass
            return False, f"El servidor falló al iniciar (código {proc.returncode}):\n   {err_snippet}"


        try:
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=2) as resp:
                if resp.status == 200:
                    return True, "OK"
        except Exception:
            time.sleep(1)
    return False, "El servidor no respondió a tiempo dentro del timeout permitido."


def load_preset_for_model(model_name):
    stem = split_base_stem(model_name)
    candidates = [
        PRESETS_DIR / f"{stem}.conf",
        PRESETS_DIR / f"{model_name}.conf"
    ]
    for c in candidates:
        if c.exists():
            return parse_preset_file(c)
    
    stem_l = stem.lower()
    patterns = [
        ("gemma-4-26b", "*gemma-4-26B*.conf"),
        ("gemma-4-e4b", "*gemma-4-E4B*.conf"),
        ("gemma-4-e2b", "*gemma-4-E2B*.conf"),
        ("ling-3", "*Ling-3.0*.conf"),
        ("nanbeige4.3", "*Nanbeige4.3*.conf"),
        ("nanbeige", "*Nanbeige*.conf"),
        ("minicpm5", "*MiniCPM5*.conf"),
        ("minicpm", "*MiniCPM*.conf"),
        ("qwen4-35b", "*Qwen4-35B*.conf"),
        ("qwen4", "*Qwen4*.conf"),
        ("qwen3.6-35b", "*Qwen3.6-35B*.conf"),
        ("qwen3.5-9b", "*Qwen3.5-9B*.conf"),
        ("qwen3.5-4b", "*Qwen3.5-4B*.conf"),
        ("qwen3.5-0.8b", "*Qwen3.5-0.8B*.conf"),
        ("nemotron", "*Nemotron*.conf"),
        ("bonsai", "*Ternary-Bonsai*.conf"),
        ("ternary", "*Ternary-Bonsai*.conf"),
    ]
    for needle, glob_pat in patterns:
        if needle in stem_l:
            p = sorted(PRESETS_DIR.glob(glob_pat))
            if p:
                return parse_preset_file(p[0])

    return {}


def parse_preset_file(path):
    data = {}
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"): continue
            if "=" in line:
                k, v = line.split("=", 1)
                data[k.strip()] = v.strip().strip('"').strip("'")
    return data


def find_draft_model_path(draft_name):
    """Locate a draft GGUF model across workspace and user models directories."""
    if not draft_name:
        return None
    direct = Path(draft_name)
    if direct.is_file():
        return direct
    target_lower = draft_name.lower()
    search_dirs = [MODELS_DIR]
    home_models = Path.home() / "models"
    if home_models.exists():
        search_dirs.append(home_models)
    for d in search_dirs:
        if not d.exists():
            continue
        for f in d.rglob("*.gguf"):
            if f.name.lower() == target_lower:
                return f
    return None


def _inspect_running_server(port: int = 1234) -> dict | None:
    """Inspect active llama-server on localhost without terminating it."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/props", timeout=1.5) as resp:
            props = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(props, dict):
            return {
                "port": port,
                "model_path": str(props.get("model_path") or ""),
                "model_alias": str(props.get("model_alias") or ""),
                "n_ctx": int((props.get("default_generation_settings") or {}).get("n_ctx") or 0),
            }
    except Exception:
        pass
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1.0) as resp:
            if resp.status == 200:
                return {"port": port, "model_path": "", "model_alias": "", "n_ctx": 0}
    except Exception:
        pass
    return None


def _is_same_loaded_model(running_model_path: str, target_model_path: Path) -> bool:
    """Return True if an already-running server's GGUF path matches target_model_path."""
    if not running_model_path:
        return False
    norm_run = os.path.normcase(os.path.normpath(running_model_path.strip()))
    norm_tgt = os.path.normcase(os.path.normpath(str(target_model_path)))
    if norm_run == norm_tgt:
        return True
    try:
        if Path(running_model_path).resolve() == target_model_path.resolve():
            return True
    except Exception:
        pass
    run_name = Path(running_model_path).name.lower()
    tgt_name = target_model_path.name.lower()
    if run_name and run_name == tgt_name:
        return True
    return bool(run_name and split_base_stem(run_name).lower() == split_base_stem(tgt_name).lower())


def _finalize_server_for_run(preset_info) -> None:
    """Stop Arena's llama-server unless it was reused from an already-running user session."""
    if isinstance(preset_info, dict) and preset_info.get("_reused_existing_server"):
        print(c_green("\n♻️ Manteniendo servidor llama-server activo en :1234 (no fue detenido por Arena)."))
        return
    kill_server()


def _build_server_cmd(
    exe: Path,
    model_path: Path,
    name: str,
    preset: dict,
    device_arg: list[str],
    gpu_layers: str,
    ctx_size: str,
    cache_k: str,
    cache_v: str,
    fit_val: str,
    cache_ram: str = "4096",
    load_mode_val: str = "",
    lazy_mode_val: str = "",
) -> list[str]:
    """Assemble llama-server CLI command for a candidate offload/context profile."""
    effective_device_arg = [] if str(gpu_layers) == "0" else device_arg
    cmd = [
        str(exe),
        "--model", str(model_path),
        "--host", "127.0.0.1",
        "--port", "1234",
        "--threads", "6",
        "--threads-batch", "6",
        "--n-gpu-layers", str(gpu_layers),
        "--ctx-size", str(ctx_size),
        "--batch-size", "1024",
        "--ubatch-size", "256",
    ] + effective_device_arg + [
        "--jinja",
        "--flash-attn", "auto",
        "--parallel", "1",
        "--cache-ram", str(cache_ram),
        "--context-shift",
        "--cache-type-k", str(cache_k),
        "--cache-type-v", str(cache_v),
        "--alias", "localmodel",
        "--reasoning", "on",
        "--reasoning-budget", "-1" if os.environ.get("AI_ARENA_UNLIMITED_THINKING") == "1" else str(STANDARD_THINKING_BUDGET),
        "--reasoning-format", "deepseek",
        "--predict", str(STANDARD_MAX_TOKENS),
        "--timeout", "86400",
    ]
    if fit_val:
        cmd.extend(["--fit", fit_val])
        if fit_val.lower() == "on":
            cmd.extend(["--fit-ctx", str(ctx_size)])

    if load_mode_val:
        cmd.extend(["--load-mode", load_mode_val])
    if lazy_mode_val:
        cmd.extend(["--lazy-mode", lazy_mode_val])
    if preset.get("AI_OVERRIDE_TENSOR"):
        cmd.extend(["-ot", preset["AI_OVERRIDE_TENSOR"]])
    if preset.get("AI_MOE_CACHE_MIB"):
        cmd.extend(["--moe-cache-mib", str(preset["AI_MOE_CACHE_MIB"])])

    mtp = preset.get("AI_MTP", "off")
    mtp_draft = preset.get("AI_MTP_DRAFT_MAX", "2")
    spec_type = preset.get("AI_SPEC_TYPE", "")
    model_draft = preset.get("AI_MODEL_DRAFT", "")
    spec_draft_n_max = preset.get("AI_SPEC_DRAFT_N_MAX", "3")

    if not model_draft:
        m_lower = name.lower()
        if "nanbeige" in m_lower and "dflash" not in m_lower:
            spec_type = "draft-dflash2"
            model_draft = "Nanbeige4.3-3B-Dflash2-Q4_K_M.gguf"
            spec_draft_n_max = "7"
        elif "nemotron" in m_lower or "bolt" in m_lower:
            spec_type = "draft-mtp"
            model_draft = "dflash-NVIDIA-Nemotron-3.5-Bolt-E4B-Q8_0.gguf"
        elif "gemma-4-e4b" in m_lower:
            spec_type = "draft-mtp"
            model_draft = "mtp-gemma-4-E4B-it-Q4_0.gguf"
        elif "gemma-4-e2b" in m_lower:
            spec_type = "draft-mtp"
            model_draft = "mtp-gemma-4-E2B-it-Q4_0.gguf"

    if spec_type and spec_type != "none":
        if model_draft:
            draft_found = find_draft_model_path(model_draft)
            if draft_found and draft_found.exists():
                cmd.extend([
                    "--spec-type", spec_type,
                    "--spec-draft-n-max", str(spec_draft_n_max),
                    "--model-draft", str(draft_found),
                    "--n-gpu-layers-draft", str(gpu_layers),
                    "--spec-draft-type-k", str(cache_k),
                    "--spec-draft-type-v", str(cache_v),
                ])
            else:
                print(c_yellow(f"⚠️ Draft model '{model_draft}' no encontrado localmente; iniciando sin speculative draft."))
        else:
            cmd.extend(["--spec-type", spec_type, "--spec-draft-n-max", str(spec_draft_n_max)])
    elif mtp.lower() == "on" and ("mtp" in name.lower() or "qwen3.6" in name.lower() or "qwen4" in name.lower()):
        cmd.extend(["--spec-type", "draft-mtp", "--spec-draft-n-max", str(mtp_draft)])
    return cmd


def start_server_for_model(model_path, replace_running: bool | None = None):
    name = model_path.name
    preset = load_preset_for_model(name)

    # 1. Revisar primero si el servidor ya está corriendo para no tumbarlo
    running = _inspect_running_server(port=1234)
    if running is not None:
        running_path = running.get("model_path", "")
        running_ctx = int(running.get("n_ctx", 0) or 0)
        running_label = Path(running_path).name if running_path else (running.get("model_alias") or "modelo activo")
        if _is_same_loaded_model(running_path, model_path):
            preset = dict(preset)
            preset["_reused_existing_server"] = True
            if running_ctx > 0:
                preset["AI_CTX_SIZE"] = str(running_ctx)
            ctx_disp = f"n_ctx={running_ctx:,}" if running_ctx > 0 else "activo"
            print(c_green(f"♻️ Servidor llama-server ya activo en :1234 con '{running_label}' ({ctx_disp}) — reutilizando sin reiniciarlo."))
            return True, preset

        if replace_running is None:
            replace_running = os.environ.get("AI_ARENA_REPLACE_SERVER", "").lower() in ("1", "true", "yes", "s", "si")
        if not replace_running:
            if sys.stdin and sys.stdin.isatty():
                print(c_yellow(f"\n⚠️ Ya tienes corriendo '{running_label}' en http://127.0.0.1:1234."))
                ans = input(f"¿Detenerlo para evaluar '{name}'? (s=detener y correr arena / n=conservar sin tirarlo) [n]: ").strip().lower()
                if ans not in ("s", "si", "y", "yes"):
                    print(c_green("✦ Servidor activo conservado sin cambios en :1234."))
                    return False, "CANCELLED_KEEP_EXISTING"
            else:
                return False, f"Servidor activo en :1234 con otro modelo ({running_label}); no se detuvo automáticamente."

    kill_server()

    is_prism = any(x in name.lower() for x in ["ternary", "bonsai", "ptq1_0", "pq2_0"])
    exe = resolve_llama_bin(is_prism=is_prism)

    device_arg = []
    devices_out = ""
    try:
        dev_res = subprocess.run([str(exe), "--list-devices"], capture_output=True, text=True, timeout=5)
        devices_out = (dev_res.stdout or "") + (dev_res.stderr or "")
        if "Vulkan0" in devices_out:
            device_arg = ["--device", "Vulkan0"]
        elif "CUDA0" in devices_out:
            device_arg = ["--device", "CUDA0"]
    except Exception:
        pass
    if not device_arg and sys.platform == "win32":
        device_arg = ["--device", "Vulkan0"]

    help_out = ""
    try:
        help_res = subprocess.run([str(exe), "--help"], capture_output=True, text=True, timeout=5)
        help_out = (help_res.stdout or "") + (help_res.stderr or "")
    except Exception:
        pass

    hw_mode = os.environ.get("AI_HARDWARE_MODE", "").strip().upper()
    has_discrete_gpu = any(tag in devices_out for tag in ("CUDA0", "ROCm", "HIP", "Radeon", "GeForce", "RTX"))
    is_intel_igpu = (hw_mode == "INTEL") or (
        sys.platform != "win32" and "Intel(R) Graphics" in devices_out and not has_discrete_gpu
    )

    model_bytes = get_split_group_size_bytes(model_path)
    size_gb = model_bytes / (1024**3)
    default_layers = "99" if size_gb <= 4.5 else "auto"
    gpu_layers = str(preset.get("AI_GPU_LAYERS", default_layers))
    raw_ctx = int(preset.get("AI_CTX_SIZE", str(MIN_ARENA_CTX_SIZE)))
    ctx_size = str(max(MIN_ARENA_CTX_SIZE, raw_ctx))
    cache_k = preset.get("AI_CACHE_TYPE_K", "q4_0")
    cache_v = preset.get("AI_CACHE_TYPE_V", "q4_0")
    default_fit = "off" if (gpu_layers.isdigit() and int(gpu_layers) >= 99) else ("on" if gpu_layers.lower() == "auto" else "")
    fit_val = preset.get("AI_FIT", default_fit)
    cache_ram = os.environ.get("AI_CACHE_RAM", "512" if is_intel_igpu else "4096")
    load_mode_val = preset.get("AI_LOAD_MODE", "")
    lazy_mode_val = preset.get("AI_LAZY_MODE", "")

    if is_intel_igpu:
        if not load_mode_val and "--load-mode" in help_out:
            load_mode_val = "mmap"
        if not lazy_mode_val and "--lazy-mode" in help_out:
            lazy_mode_val = "on"
        if model_bytes > 6 * 1024 ** 3 and not os.environ.get("AI_ARENA_FORCE_GPU_LAYERS"):
            gpu_layers = "0"
            fit_val = ""
            device_arg = []
        elif str(gpu_layers) == "0":
            device_arg = []
    elif str(gpu_layers) == "0":
        device_arg = []

    profiles: list[tuple[str, str, str, str, str, str]] = [
        ("perfil principal", gpu_layers, ctx_size, cache_k, cache_v, fit_val),
    ]
    if not (is_intel_igpu and model_bytes > 6 * 1024 ** 3):
        if (gpu_layers.lower(), cache_k.lower(), fit_val.lower()) != ("auto", "q4_0", "on"):
            profiles.append(("fallback auto-fit + q4_0", "auto", ctx_size, "q4_0", "q4_0", "on"))
        if int(ctx_size) > 24576:
            profiles.append(("fallback seguro ctx=24576 + q4_0", "auto", "24576", "q4_0", "q4_0", "on"))
    elif int(ctx_size) > 24576:
        profiles.append(("fallback seguro CPU ctx=24576 + q4_0", "0", "24576", "q4_0", "q4_0", ""))

    global _ACTIVE_LOG_HANDLE
    log_file = PROJECT_ROOT / "llama-server.log"
    oom_markers = (
        "failed to allocate",
        "out of memory",
        "failed to initialize the context",
        "failed to create_context",
        "failed to fit params",
    )

    last_msg = "El servidor falló al iniciar."
    for idx, (label, p_layers, p_ctx, p_ck, p_cv, p_fit) in enumerate(profiles):
        if idx > 0:
            print(c_yellow(f"⚠️ Reintentando arranque con {label} (layers={p_layers}, ctx={p_ctx}, KV={p_ck}, fit={p_fit or 'default'})..."))
        cmd = _build_server_cmd(
            exe,
            model_path,
            name,
            preset,
            device_arg,
            p_layers,
            p_ctx,
            p_ck,
            p_cv,
            p_fit,
            cache_ram=cache_ram,
            load_mode_val=load_mode_val,
            lazy_mode_val=lazy_mode_val,
        )
        _ACTIVE_LOG_HANDLE = open(log_file, "w", encoding="utf-8", errors="replace")
        proc = subprocess.Popen(
            cmd,
            stdout=_ACTIVE_LOG_HANDLE,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        )
        ok, msg = wait_for_server(proc=proc, port=1234, timeout=75)
        if ok:
            preset = dict(preset)
            preset["AI_CTX_SIZE"] = p_ctx
            return True, preset
        last_msg = msg
        kill_server()
        low_msg = str(msg).lower()
        if not any(m in low_msg for m in oom_markers):
            break
    return False, last_msg


class RepetitionGuard:
    """Detecta bucles degenerativos en streaming para cortar modelos atascados."""

    def __init__(self) -> None:
        self._tail = ""
        self._line_buf = ""
        self._recent_lines: deque[str] = deque(maxlen=36)
        self._line_counts: Counter[str] = Counter()
        self.triggered = False
        self.reason = ""

    def feed(self, text: str) -> bool:
        if self.triggered or not text:
            return self.triggered
        self._tail = (self._tail + text)[-2400:]

        # 1. Bloque repetido consecutivo al final del stream (ej. reglas CSS o frases)
        norm_tail = re.sub(r"\r\n?", "\n", self._tail)
        norm_tail = re.sub(r"\n{2,}", "\n", norm_tail)
        if len(norm_tail) >= 60 and norm_tail.count(norm_tail[-12:]) >= 5:
            max_period = min(320, len(norm_tail) // 5)
            for period in range(12, max_period + 1):
                unit = norm_tail[-period:]
                stripped = unit.strip()
                if len(stripped) < 12 or len(set(stripped)) < 4:
                    continue
                if norm_tail.endswith(unit * 5):
                    snippet = " ".join(stripped.splitlines())[:80]
                    self.triggered = True
                    self.reason = f"Bloque repetido 5+ veces seguidas: '{snippet}'"
                    return True

        # 2. Misma línea no trivial repetida en ventana reciente
        self._line_buf += text.replace("\r\n", "\n")
        if "\n" in self._line_buf:
            parts = self._line_buf.split("\n")
            self._line_buf = parts[-1]
            for raw_line in parts[:-1]:
                line = raw_line.strip()
                if len(line) < 16 or len(set(line)) < 5:
                    continue
                if len(self._recent_lines) == self._recent_lines.maxlen:
                    oldest = self._recent_lines.popleft()
                    self._line_counts[oldest] -= 1
                    if self._line_counts[oldest] <= 0:
                        del self._line_counts[oldest]
                self._recent_lines.append(line)
                self._line_counts[line] += 1
                if self._line_counts[line] >= 8:
                    self.triggered = True
                    self.reason = f"Línea repetida {self._line_counts[line]} veces seguidas: '{line[:80]}'"
                    return True

        # 3. Línea continua sin saltos (>4000 chars) en bucle
        if len(self._line_buf) > 4000:
            tail = self._line_buf[-1500:]
            if tail.count(tail[-6:]) >= 6:
                for period in range(6, 201):
                    unit = tail[-period:]
                    stripped = unit.strip()
                    if len(stripped) >= 6 and len(set(stripped)) >= 3 and tail.endswith(unit * 6):
                        self.triggered = True
                        self.reason = f"Secuencia repetida sin saltos de línea: '{stripped[:60]}'"
                        return True

        return False


class ArenaStreamer:
    """Maneja el streaming en tiempo real distinguiendo razonamiento, código y bucles."""
    def __init__(self):
        self.state = "idle"  # "idle", "thought", "code"
        self.accumulated_thought = []
        self.accumulated_content = []
        self.raw_buffer = ""
        self.completion_tokens = 0
        self.thought_token_count = 0
        self.code_token_count = 0
        self.thought_guard = RepetitionGuard()
        self.code_guard = RepetitionGuard()
        self.loop_detected = False
        self.loop_reason = ""
        self.saw_reasoning_field = False


    def process_delta(self, delta):
        thought = delta.get("reasoning_content") or delta.get("thought") or ""
        content = delta.get("content") or ""

        if thought:
            self.saw_reasoning_field = True
            self.completion_tokens += 1
            if self.state == "idle":
                self.state = "thought"
                print(f"\n\n{c_yellow('🧠 [Razonamiento / Thinking]:')}\n\033[0;33m", end="", flush=True)
            self._write_thought(thought)
            if self.loop_detected:
                return

        if not content:
            return

        if self.state == "thought" and self.saw_reasoning_field and not content.lstrip().startswith("<think>"):
            self.state = "code"
            print(f"\033[0m\n\n{c_green('💻 [Generando Código / Snake Game]:')}\n\033[0;32m", end="", flush=True)

        self.completion_tokens += 1
        text = self.raw_buffer + content
        self.raw_buffer = ""

        while text and not self.loop_detected:
            if self.state != "code":
                if self.state == "idle":
                    # Si el modelo no usa canal separado y abre con <think> o directo con HTML
                    if text.lstrip().startswith("<think>"):
                        self.state = "thought"
                        print(f"\n\n{c_yellow('🧠 [Razonamiento / Thinking]:')}\n\033[0;33m", end="", flush=True)
                    else:
                        self.state = "code"
                        print(f"\033[0m\n\n{c_green('💻 [Generando Código / Snake Game]:')}\n\033[0;32m", end="", flush=True)
                        continue

                triggers = ["</think>", "</thought>", "```html", "```HTML", "```\n<!DOCTYPE", "<!DOCTYPE html>", "<!doctype html>", "<html"]
                found_pos = -1
                found_trigger = None

                for trg in triggers:
                    p = text.find(trg)
                    if p != -1 and (found_pos == -1 or p < found_pos):
                        found_pos = p
                        found_trigger = trg

                if found_pos != -1:
                    before = text[:found_pos]
                    if before:
                        self._write_thought(before)
                    self.state = "code"
                    print(f"\033[0m\n\n{c_green('💻 [Generando Código / Snake Game]:')}\n\033[0;32m", end="", flush=True)
                    if found_trigger in ["</think>", "</thought>"]:
                        text = text[found_pos + len(found_trigger):]
                    else:
                        text = text[found_pos:]
                    continue

                prefixes = ("</thought", "</thoug", "</thou", "</tho", "</think", "</thin", "</thi", "</th", "</t", "</",
                            "```html", "```htm", "```ht", "```h", "```", "`",
                            "<!DOCTYPE html", "<!DOCTYPE", "<!DOC", "<!D", "<!",
                            "<html", "<htm", "<ht", "<")
                matched_p = None
                for p in prefixes:
                    if text.endswith(p):
                        matched_p = p
                        break
                if matched_p:
                    self.raw_buffer = matched_p
                    text = text[:-len(matched_p)]

                if text:
                    self._write_thought(text)
                    text = ""
            else:
                self._write_code(text)
                text = ""


    def _write_thought(self, text):
        if not text: return
        self.accumulated_thought.append(text)
        self.thought_token_count += 1
        sys.stdout.write(text)
        sys.stdout.flush()
        if self.thought_guard.feed(text):
            self.loop_detected = True
            self.loop_reason = f"[Thinking] {self.thought_guard.reason}"


    def _write_code(self, text):
        if not text: return
        self.accumulated_content.append(text)
        self.code_token_count += 1
        sys.stdout.write(text)
        sys.stdout.flush()
        if self.code_guard.feed(text):
            self.loop_detected = True
            self.loop_reason = f"[Código] {self.code_guard.reason}"


    def close(self):
        if self.raw_buffer and not self.loop_detected:
            if self.state == "thought":
                self._write_thought(self.raw_buffer)
            else:
                self._write_code(self.raw_buffer)
            self.raw_buffer = ""
        sys.stdout.write("\033[0m\n")
        sys.stdout.flush()


def extract_html_code(text):
    """Extract HTML from fenced or raw blocks, handling truncated streams cleanly."""
    if not text:
        return ""
    search_text = text
    think_close = max(text.rfind("</think>"), text.rfind("</thought>"))
    if think_close != -1:
        after_think = text[think_close:].split(">", 1)[-1]
        if "<html" in after_think.lower() or "<!doctype" in after_think.lower():
            search_text = after_think

    match = re.search(r"```(?:html)?\s*(<!DOCTYPE html[\s\S]*?|<html[\s\S]*?)```", search_text, re.IGNORECASE)
    if match:
        return match.group(1).strip()
    html_match = re.search(r"(<!DOCTYPE html[\s\S]*?</html>|<html[\s\S]*?</html>)", search_text, re.IGNORECASE)
    if html_match:
        return html_match.group(1).strip()
    # Handle outputs cut off at max_tokens before </html> or closing fence
    unclosed_fence = re.search(r"```(?:html)?\s*(<!DOCTYPE html[\s\S]*|<html[\s\S]*)", search_text, re.IGNORECASE)
    if unclosed_fence:
        return unclosed_fence.group(1).strip()
    unclosed_html = re.search(r"(<!DOCTYPE html[\s\S]*|<html[\s\S]*)", search_text, re.IGNORECASE)
    if unclosed_html:
        return unclosed_html.group(1).strip()
    return search_text.strip()


def evaluate_code_deep(code_str):
    """Run strict Node DOM + real headless Chrome/Edge CDP verification."""
    return evaluate_snake_html(code_str, use_browser=True)


def estimate_tokens(text):
    """Estimación conservadora (~2.4 chars/token) segura para HTML/CSS/JS denso."""
    if not text:
        return 0
    return max(1, int(len(text) / 2.4))


def check_and_compact_context(messages, max_ctx=MIN_ARENA_CTX_SIZE, reserve_tokens=6144, force=False):
    """
    Context Compaction: Compacta el historial de conversación cuando excede
    la ventana segura de contexto, conservando el prompt base, el último código y el reporte de fallos.
    """
    total_est = sum(estimate_tokens(m["content"]) for m in messages)
    safe_limit = max(4096, max_ctx - reserve_tokens)
    if not force and total_est <= safe_limit:
        return messages

    print(c_yellow(f"\n⚡ [Context Compaction Activo]: El historial alcanzó ~{int(total_est)} tokens (límite seguro: {safe_limit})."))
    print(c_yellow(f"   Compactando turnos previos para proteger VRAM (8GB) y RAM (16GB)..."))

    system_msg = messages[0]
    initial_user = messages[1] if len(messages) > 1 else {"role": "user", "content": BENCHMARK_PROMPT}

    if len(messages) <= 3:
        # Incluso con 3 mensajes, recortar el contenido antiguo si supera el límite
        trimmed = [system_msg, initial_user]
        for msg in messages[2:]:
            trimmed.append({"role": msg["role"], "content": msg["content"][-6000:]})
        return trimmed

    last_assistant = messages[-2] if messages[-2]["role"] == "assistant" else messages[-1]
    last_user_feedback = messages[-1] if messages[-1]["role"] == "user" else None

    summary_text = (
        "[RESUMEN DE COMPACTACIÓN DE ITERACIONES PREVIAS]:\n"
        "El modelo ya ha realizado iteraciones de diseño previas del juego Snake.\n"
        "Se ha descartado el historial intermedio antiguo para liberar ventana de contexto.\n"
        "Continúa trabajando sobre el último código entregado y las últimas observaciones de pruebas.\n"
    )

    new_messages = [
        system_msg,
        {"role": "user", "content": initial_user["content"]},
        {"role": "assistant", "content": summary_text + "\nÚltimo código entregado (extracto):\n" + last_assistant["content"][-6000:]}
    ]
    if last_user_feedback and last_user_feedback is not last_assistant:
        new_messages.append(last_user_feedback)

    new_est = sum(estimate_tokens(m["content"]) for m in new_messages)
    print(c_green(f"✓ Contexto reducido de ~{int(total_est)} a ~{int(new_est)} tokens. Espacio libre para nuevas iteraciones.\n"))
    return new_messages


def build_iteration_feedback(iteration, score, failed_items, previous_code):
    """Build TDD failure feedback prompt for the next arena iteration."""
    lines = [
        f"=== REPORTE DE EVALUACIÓN AUTOMÁTICA DEL HARNESS (ITERACIÓN {iteration}) ===",
        f"Puntuación alcanzada: {score}/100",
        "",
        "FALLOS Y CARENCIAS DETECTADAS EN TU CÓDIGO:",
    ]
    for idx, item in enumerate(failed_items, 1):
        lines.append(f"{idx}. {item}")

    if previous_code and "</html>" not in previous_code.lower():
        lines.append(
            f"{len(failed_items) + 1}. El archivo quedó truncado antes de cerrar </html>. "
            "Mantén tu razonamiento conciso y escribe el HTML completo dentro del límite de salida."
        )

    lines.extend([
        "",
        "INSTRUCCIONES OBLIGATORIAS PARA ESTA ITERACIÓN:",
        "1. Tu código se prueba automáticamente en un NAVEGADOR REAL headless (Chrome/Edge) y en Node.js con DOM estricto.",
        "2. Utiliza tu presupuesto de razonamiento (thinking budget) para diagnosticar la causa exacta de cada uno de los fallos reportados arriba (errores JS, IDs inexistentes, canvas vacío, overlay bloqueando clics o juego congelado).",
        "3. Soluciona cada fallo asegurando que:",
        "   - Si hubo errores de sintaxis, consola o referencia nula en DOM, queden 100% corregidos y todos los IDs existan en el HTML.",
        "   - Al abrir la página se vea el juego listo para jugar (canvas dibujado o botón Start/Iniciar visible, no un overlay oculto ni bloques superpuestos) y al pulsar ArrowRight/ArrowDown la serpiente avance y choque mostrando GAME OVER.",
        "   - Si faltaba Web Audio API o audioCtx.resume(), desbloquéalo dentro del click/tecla de inicio.",
        "   - Si faltaban controles táctiles, implementa el D-Pad virtual en pantalla con eventos touchstart/touchend.",
        "4. Entrega el archivo HTML completo desde <!DOCTYPE html> hasta </html> dentro de un bloque ```html ... ```. Cero fragmentos parciales, cero placeholders.",
        "",
    ])
    return "\n".join(lines)


def _safe_float(val, default):
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val, default):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def query_model_streaming(messages, port=1234, max_tokens=STANDARD_MAX_TOKENS, max_ctx=MIN_ARENA_CTX_SIZE, preset_info=None):
    url = f"http://127.0.0.1:{port}/v1/chat/completions"
    preset_info = preset_info if isinstance(preset_info, dict) else {}

    est_prompt_tokens = sum(estimate_tokens(m["content"]) for m in messages)
    safe_max_tokens = min(max_tokens, max(2048, max_ctx - est_prompt_tokens - 512))

    temp = _safe_float(preset_info.get("AI_TEMPERATURE"), 0.6)
    top_p = _safe_float(preset_info.get("AI_TOP_P"), 0.95)
    top_k = _safe_int(preset_info.get("AI_TOP_K"), 40)
    min_p = preset_info.get("AI_MIN_P")
    repeat_penalty = _safe_float(preset_info.get("AI_REPEAT_PENALTY"), 1.1)
    presence_penalty = _safe_float(preset_info.get("AI_PRESENCE_PENALTY"), 0.15)

    payload = {
        "model": "localmodel",
        "messages": messages,
        "temperature": temp,
        "top_p": top_p,
        "top_k": top_k,
        "repeat_penalty": repeat_penalty,
        "presence_penalty": presence_penalty,
        "frequency_penalty": 0.1,
        "max_tokens": safe_max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if min_p is not None and str(min_p).strip() != "":
        payload["min_p"] = _safe_float(min_p, 0.01)

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}
    )

    t0 = time.time()
    streamer = ArenaStreamer()
    real_prompt_tokens = 0
    real_completion_tokens = 0

    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data: "):
                    continue
                data_str = line[6:]
                if data_str == "[DONE]":
                    break
                try:
                    chunk = json.loads(data_str)
                except Exception:
                    continue

                usage = chunk.get("usage")
                if isinstance(usage, dict):
                    if usage.get("prompt_tokens"):
                        real_prompt_tokens = int(usage["prompt_tokens"])
                    if usage.get("completion_tokens"):
                        real_completion_tokens = int(usage["completion_tokens"])

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta", {})
                streamer.process_delta(delta)

                if streamer.loop_detected:
                    print(c_red(f"\n\n🚫 [BUCLE REPETITIVO DETECTADO]: {streamer.loop_reason}"))
                    print(c_red("   Abortando generación en tiempo real para descalificar el modelo..."))
                    break

        streamer.close()

    except urllib.error.HTTPError as e:
        streamer.close()
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        detail = f"HTTP {e.code}: {err_body[:300] or e.reason}"
        print(c_red(f"\n❌ Error durante streaming: {detail}"))
        return StreamResult(output=None, error=detail)
    except Exception as e:
        streamer.close()
        detail = str(e)
        print(c_red(f"\n❌ Error durante streaming: {detail}"))
        return StreamResult(output=None, error=detail)

    t_total = time.time() - t0
    completion_tokens = real_completion_tokens or streamer.completion_tokens
    tok_sec = completion_tokens / t_total if t_total > 0 else 0.0

    full_output = "".join(streamer.accumulated_content)
    if not full_output.strip() and streamer.accumulated_thought:
        full_output = "".join(streamer.accumulated_thought)

    prompt_tokens = real_prompt_tokens or est_prompt_tokens
    return StreamResult(
        output=full_output,
        completion_tokens=completion_tokens,
        prompt_tokens=prompt_tokens,
        tok_sec=tok_sec,
        elapsed_s=t_total,
        thought_tokens=streamer.thought_token_count,
        code_tokens=streamer.code_token_count,
        loop_detected=streamer.loop_detected,
        loop_reason=streamer.loop_reason,
    )


def run_loop_engineering_benchmark(
    model_path,
    max_session_tokens=MAX_TEST_TOKEN_BUDGET,
    max_iterations=4,
    mode_label="loop",
):
    """
    Harness de Loop Engineering / TDD iterativo:
    Ejecuta el modelo, testea el resultado con Node.js y verificadores profundos,
    le entrega feedback de fallos al modelo y permite que itere hasta alcanzar 100/100
    (con presupuesto ilimitado o el límite configurado en max_session_tokens).
    """
    model_name = model_path.name
    print(c_cyan(f"\n========================================================"))
    print(c_yellow(f"🚀 INICIANDO HARNESS ARENA {ARENA_TRACK.upper()} ({mode_label.upper()}): {model_name}"))
    print(c_cyan(f"========================================================"))
    print(f"📦 Tamaño: {get_split_group_size_bytes(model_path) / (1024**3):.2f} GB")
    print(f"🧠 Thinking Budget: {STANDARD_THINKING_BUDGET} tokens / iteración")
    print(f"📤 Ventana Max Output: {STANDARD_MAX_TOKENS} tokens / iteración")
    budget_str = f"{max_session_tokens:,} tokens" if max_session_tokens and max_session_tokens > 0 else "Ilimitado (∞, estilo TUI)"
    print(f"🎯 Presupuesto Total de Sesión: {budget_str}")
    print(f"🔄 Máximo de Iteraciones TDD: {max_iterations}")


    print(c_blue("\n✦ Verificando servidor llama-server en :1234 / iniciando con preset calibrado..."))
    ok, preset_info = start_server_for_model(model_path)
    if not ok:
        if preset_info == "CANCELLED_KEEP_EXISTING":
            return {"interrupted": True, "kept_existing_server": True}
        print(c_red(f"❌ Error al iniciar servidor: {preset_info}"))
        return None


    raw_runtime_ctx = int(preset_info.get("AI_CTX_SIZE", str(MIN_ARENA_CTX_SIZE))) if isinstance(preset_info, dict) else MIN_ARENA_CTX_SIZE
    ctx_limit = raw_runtime_ctx if (isinstance(preset_info, dict) and preset_info.get("_reused_existing_server")) else max(MIN_ARENA_CTX_SIZE, raw_runtime_ctx)

    model_safe_dir = RESULTS_DIR / split_base_stem(model_name)
    model_safe_dir.mkdir(parents=True, exist_ok=True)

    messages = [
        {"role": "system", "content": "Eres un ingeniero de software senior y desarrollador experto en videojuegos web trabajando en un entorno TDD (Test-Driven Development). Genera código limpio, autocontenido y funcional sin texto conversacional superfluo."},
        {"role": "user", "content": BENCHMARK_PROMPT}
    ]

    total_session_tokens = 0
    total_in_tokens = 0
    total_out_tokens = 0
    iteration = 1
    best_score = 0
    best_code = ""
    best_passed = []
    best_failed = []
    total_time = 0.0
    speeds = []
    disqualified = False
    disqualified_reason = ""

    try:
        while iteration <= max_iterations and (not max_session_tokens or max_session_tokens <= 0 or total_session_tokens < max_session_tokens):
            print(c_cyan(f"\n──────────────────────────────────────────────────────────"))
            print(c_yellow(f"🔄 ITERACIÓN {iteration} / {max_iterations}"))
            if max_session_tokens and max_session_tokens > 0:
                print(f"📊 Presupuesto usado: {c_bold(f'{total_session_tokens:,}')} / {max_session_tokens:,} tokens (Restante: {max_session_tokens - total_session_tokens:,})")
            else:
                print(f"📊 Tokens acumulados: {c_bold(f'{total_session_tokens:,}')} (Presupuesto: ∞ Ilimitado)")
            print(c_cyan(f"──────────────────────────────────────────────────────────"))

            messages = check_and_compact_context(messages, max_ctx=ctx_limit)

            print(c_cyan(f"✦ Generando y razonando en tiempo real (iteración {iteration}):"))
            res = query_model_streaming(messages, max_ctx=ctx_limit, preset_info=preset_info)
            if res.output is None and "exceeds the available context size" in res.error.lower():
                print(c_yellow("⚠️ El contexto excedió la ventana real; compactando de forma agresiva y reintentando..."))
                messages = check_and_compact_context(messages, max_ctx=ctx_limit, force=True)
                res = query_model_streaming(messages, max_ctx=ctx_limit, preset_info=preset_info)

            if res.output is None:
                print(c_red(f"❌ Falló la consulta al modelo: {res.error}"))
                break

            turn_tokens = res.prompt_tokens + res.completion_tokens
            total_session_tokens += turn_tokens
            total_in_tokens += res.prompt_tokens
            total_out_tokens += res.completion_tokens
            total_time += res.elapsed_s
            if res.tok_sec > 0:
                speeds.append(res.tok_sec)

            try:
                save_res = record_usage(
                    res.prompt_tokens,
                    res.completion_tokens,
                    query_type=f"arena_{mode_label}",
                    model=model_name,
                )
                if save_res.get("recorded"):
                    print(c_green(f"\n💸 Alcancía: +${save_res['delta_savings']:.4f} USD ({res.prompt_tokens:,} in / {res.completion_tokens:,} out) -> Total ${save_res['total_savings']:.2f} USD"))
            except Exception:
                pass

            if res.loop_detected:
                disqualified = True
                disqualified_reason = res.loop_reason
                best_score = 0
                best_passed = []
                best_failed = [f"DESCALIFICADO: {disqualified_reason}"]
                html_snippet = extract_html_code(res.output)[:12000]
                iter_file = model_safe_dir / f"snake_iter_{iteration}.html"
                iter_file.write_text(html_snippet, encoding="utf-8")

                disq_html = (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Modelo Descalificado</title></head>"
                    "<body style='background:#0f172a;color:#f87171;font-family:sans-serif;padding:2rem'>"
                    f"<h1>🚫 MODELO DESCALIFICADO: {model_name}</h1>"
                    f"<p><strong>Motivo:</strong> {disqualified_reason}</p>"
                    f"<p><strong>Iteración:</strong> {iteration}/{max_iterations}</p>"
                    "</body></html>"
                )
                (model_safe_dir / "snake.html").write_text(disq_html, encoding="utf-8")

                print(c_red(f"\n══════════════════════════════════════════════════════════"))
                print(c_red(f"🚫 MODELO DESCALIFICADO EN ITERACIÓN {iteration}"))
                print(c_red(f"   Motivo: {disqualified_reason}"))
                print(c_red(f"   Puntuación anulada: 0/100 (no continúa al resto de iteraciones)"))
                print(c_red(f"══════════════════════════════════════════════════════════"))
                break

            print(f"\n\n{c_green('✓ Generación completada:')} {res.completion_tokens} tokens (🧠 Pensamiento: {res.thought_tokens} | 💻 Código: {res.code_tokens}) | ⚡ {res.tok_sec:.2f} tok/s")

            html_code = extract_html_code(res.output)

            iter_file = model_safe_dir / f"snake_iter_{iteration}.html"
            with open(iter_file, "w", encoding="utf-8") as f:
                f.write(html_code)

            score, details, passed, failed = evaluate_code_deep(html_code)

            print(f"\n\n{c_cyan('══════════════════════════════════════════════════════════')}")
            print(f"📊 {c_yellow(f'DIAGNÓSTICO AUTOMÁTICO DE ITERACIÓN {iteration}')}: Puntuación {c_bold(f'{score}/100')}")
            print(c_cyan("══════════════════════════════════════════════════════════"))
            for p in passed:
                print(c_green(f"   ✓ {p}"))
            for f in failed:
                print(c_red(f"   ❌ {f}"))

            if score >= best_score and html_code:
                best_score = score
                best_code = html_code
                best_passed = passed
                best_failed = failed
                final_file = model_safe_dir / "snake.html"
                with open(final_file, "w", encoding="utf-8") as f:
                    f.write(best_code)

            if score == 100:
                print(c_green(f"\n🎉 ¡PERFECCIÓN ALCANZADA EN ITERACIÓN {iteration}! (100/100 pts)"))
                print(c_green("El modelo satisfizo absolutamente todos los requerimientos y pasó las pruebas sin errores."))
                break

            if max_session_tokens and max_session_tokens > 0 and total_session_tokens >= max_session_tokens:
                print(c_yellow(f"\n⚠️ Presupuesto total de {max_session_tokens:,} tokens alcanzado. Finalizando ciclo TDD."))
                break

            if iteration < max_iterations:
                feedback = build_iteration_feedback(iteration, score, failed, html_code)
                # Conservar el HTML completo hasta 28k chars para evitar truncar </script> en iteraciones
                clean_hist_code = html_code if len(html_code) <= 28000 else html_code[:28000] + "\n<!-- ...truncado por longitud... -->"
                messages.append({"role": "assistant", "content": clean_hist_code or res.output[:6000]})
                messages.append({"role": "user", "content": feedback})
                print(c_blue(f"\n✦ Enviando reporte de fallos al modelo para la iteración {iteration + 1}..."))

            iteration += 1

    finally:
        _finalize_server_for_run(preset_info)

    avg_speed = sum(speeds) / len(speeds) if speeds else 0.0
    final_out = model_safe_dir / "snake.html"

    if disqualified:
        print(c_red(f"\n🚫 Torneo terminado para {model_name}: DESCALIFICADO (0/100)"))
        print(c_red(f"   Motivo: {disqualified_reason}"))
    else:
        print(c_green(f"\n✓ Torneo finalizado para {model_name}."))
        print(f"🏆 Puntuación Final: {c_yellow(f'{best_score}/100')}")
    print(f"💾 Archivo guardado en: {c_cyan(str(final_out))}")
    print(f"📊 Tokens totales consumidos: {total_session_tokens:,} | Velocidad promedio: {avg_speed:.2f} tok/s")

    bench_res = {
        "model": model_name,
        "harness_version": ARENA_TRACK,
        "mode": mode_label,
        "size_gb": round(get_split_group_size_bytes(model_path) / (1024**3), 2),
        "tokens": total_session_tokens,
        "input_tokens": total_in_tokens,
        "output_tokens": total_out_tokens,
        "time_s": round(total_time, 2),
        "speed": round(avg_speed, 2),
        "score": 0 if disqualified else best_score,
        "disqualified": disqualified,
        "disqualified_reason": disqualified_reason,
        "passed_checks": best_passed,
        "failed_checks": best_failed,
        "iterations": min(iteration, max_iterations),
        "out_file": str(final_out),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
    }
    try:
        with open(model_safe_dir / "stats.json", "w", encoding="utf-8") as sf:
            json.dump(bench_res, sf, indent=2)
    except Exception:
        pass
    return bench_res


def _find_ripgrep_exe() -> Path | None:
    """Locate ripgrep binary on PATH or inside VS Code / IDE bundles on Windows."""
    found = shutil.which("rg") or shutil.which("rg.exe")
    if found:
        return Path(found)
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        roots = [
            local_app / "Programs" / "Microsoft VS Code",
            local_app / "Programs" / "Antigravity",
            local_app / "Programs" / "cursor",
        ]
        for root in roots:
            if not root.exists():
                continue
            for rg_cand in root.rglob("rg.exe"):
                if rg_cand.is_file():
                    return rg_cand
    return None


def _ensure_harness_python_shims() -> Path:
    """Create cross-shell python/python3 and rg shims so Pi tools work cleanly."""
    shim_dir = PROJECT_ROOT / "benchmarks" / ".harness_bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    py_exe = str(Path(sys.executable).resolve())
    py_posix = py_exe.replace("\\", "/")
    if len(py_posix) >= 2 and py_posix[1] == ":":
        py_posix = "/" + py_posix[0].lower() + py_posix[2:]
    shims: list[tuple[str, str, str]] = [("python", py_exe, py_posix), ("python3", py_exe, py_posix)]
    rg_exe = _find_ripgrep_exe()
    if rg_exe and rg_exe.is_file():
        rg_win = str(rg_exe.resolve())
        rg_posix = rg_win.replace("\\", "/")
        if len(rg_posix) >= 2 and rg_posix[1] == ":":
            rg_posix = "/" + rg_posix[0].lower() + rg_posix[2:]
        shims.append(("rg", rg_win, rg_posix))
    for name, win_bin, posix_bin in shims:
        sh_path = shim_dir / name
        sh_path.write_text(f'#!/bin/sh\nexec "{posix_bin}" "$@"\n', encoding="utf-8", newline="\n")
        cmd_path = shim_dir / f"{name}.cmd"
        cmd_path.write_text(f'@echo off\r\n"{win_bin}" %*\r\n', encoding="utf-8", newline="")
        try:
            os.chmod(sh_path, 0o755)
        except Exception:
            pass
    return shim_dir


def _ensure_pi_arena_agent_dir(
    ctx_size: int,
    thinking_budget: int = STANDARD_THINKING_BUDGET,
    max_tokens: int = STANDARD_MAX_TOKENS,
) -> tuple[Path, dict]:
    """Sync Pi's agent config (models.json & settings.json) to llama-server's real n_ctx."""
    agent_dir = PROJECT_ROOT / "benchmarks" / ".harness_bin" / ".pi_agent"
    agent_dir.mkdir(parents=True, exist_ok=True)

    safe_ctx = max(8192, int(ctx_size))
    reserve_tokens = min(6144, max(4096, safe_ctx // 5))
    keep_recent = min(4096, max(2048, safe_ctx // 8))
    per_turn_max = min(int(max_tokens), max(4096, safe_ctx // 4))

    models_cfg = {
        "providers": {
            "local": {
                "baseUrl": "http://127.0.0.1:1234/v1",
                "api": "openai-completions",
                "apiKey": "local",
                "models": [
                    {
                        "id": "localmodel",
                        "name": "AI-CLI Local Engine",
                        "contextWindow": safe_ctx,
                        "maxTokens": per_turn_max,
                        "reasoning": True,
                    }
                ],
            }
        }
    }
    settings_cfg = {
        "defaultProvider": "local",
        "defaultModel": "localmodel",
        "defaultThinkingLevel": "high",
        "defaultProjectTrust": "always",
        "thinkingBudgets": {
            "low": 1024,
            "medium": 4096,
            "high": int(thinking_budget),
            "xhigh": 16384,
        },
        "compaction": {
            "enabled": True,
            "reserveTokens": reserve_tokens,
            "keepRecentTokens": keep_recent,
        },
        "retry": {
            "enabled": True,
            "maxRetries": 2,
        },
    }
    (agent_dir / "models.json").write_text(json.dumps(models_cfg, indent=2), encoding="utf-8")
    (agent_dir / "settings.json").write_text(json.dumps(settings_cfg, indent=2), encoding="utf-8")
    return agent_dir, {
        "contextWindow": safe_ctx,
        "reserveTokens": reserve_tokens,
        "keepRecentTokens": keep_recent,
        "maxTokens": per_turn_max,
    }


def _format_slot_progress(slot: dict) -> str:
    """Format a llama-server /slots entry distinguishing prefill from token generation."""
    if not isinstance(slot, dict) or not slot.get("is_processing"):
        return "generando resumen en servidor"
    next_raw = slot.get("next_token")
    next_info = next_raw[0] if isinstance(next_raw, list) and next_raw else (next_raw if isinstance(next_raw, dict) else {})
    n_dec = next_info.get("n_decoded")
    n_rem = next_info.get("n_remain")
    if n_dec is not None and int(n_dec) > 0:
        dec_i = int(n_dec)
        if n_rem is not None and int(n_rem) >= 0:
            return f"generando resumen: {dec_i:,}/{dec_i + int(n_rem):,} tokens"
        return f"generando resumen: {dec_i:,} tokens"
    np_tot = int(slot.get("n_prompt_tokens", 0) or 0)
    np_done = int(slot.get("n_prompt_tokens_processed", 0) or 0)
    if np_tot > 0 and np_done < np_tot:
        return f"prefill {np_done:,}/{np_tot:,} tokens"
    if np_tot > 0:
        return f"procesando prompt {np_tot:,} tokens"
    return "generando resumen en servidor"


def _query_slot_progress(port: int = 1234) -> str:
    """Query llama-server /slots briefly to display compaction/prefill progress."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/slots", timeout=1.0) as resp:
            slots = json.loads(resp.read().decode("utf-8", errors="replace"))
        if isinstance(slots, list) and slots:
            return _format_slot_progress(slots[0])
    except Exception:
        pass
    return "generando resumen en servidor"


def _decode_json_str_chunk(chunk: str, state: dict) -> str:
    """Decode common JSON string escapes incrementally across streaming deltas."""
    out: list[str] = []
    esc = bool(state.get("esc_pending", False))
    for ch in chunk:
        if esc:
            esc = False
            if ch == "n":
                out.append("\n")
            elif ch == "t":
                out.append("  ")
            elif ch == "r":
                continue
            else:
                out.append(ch)
        elif ch == "\\":
            esc = True
        else:
            out.append(ch)
    state["esc_pending"] = esc
    return "".join(out)


def _extract_pi_text_blocks(container) -> str:
    if not isinstance(container, dict):
        return ""
    blocks = container.get("content", [])
    if not isinstance(blocks, list):
        return ""
    parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(p for p in parts if p)


def render_pi_json_event(evt: dict, state: dict, out=None) -> None:
    """Render Pi --mode json NDJSON events live token-by-token to terminal."""
    if out is None:
        out = sys.stdout
    etype = evt.get("type", "")

    def _w(text: str) -> None:
        out.write(text)
        out.flush()

    if etype == "turn_start":
        state["turn_idx"] = int(state.get("turn_idx", 0)) + 1
        state["turn_start"] = time.time()
        state["esc_pending"] = False
        _w(f"\n\033[1;36m─── 🔄 Turno {state['turn_idx']} (Pi Agent Streaming) ───\033[0m\n")
        return

    if etype == "message_update":
        ame = evt.get("assistantMessageEvent") or {}
        sub = ame.get("type", "")
        if sub == "thinking_start":
            state["in_thinking"] = True
            _w("\033[90m[🧠 Pensando...]\n")
        elif sub == "thinking_delta":
            _w(ame.get("delta", ""))
        elif sub == "thinking_end":
            if state.get("in_thinking"):
                _w("\033[0m\n")
                state["in_thinking"] = False
        elif sub == "text_start":
            state["in_text"] = True
            _w("\n\033[1;37m💬 Respuesta:\033[0m\n")
        elif sub == "text_delta":
            _w(ame.get("delta", ""))
        elif sub == "text_end":
            if state.get("in_text"):
                _w("\n")
                state["in_text"] = False
        elif sub == "toolcall_start":
            tname = ame.get("toolName", "tool")
            state["esc_pending"] = False
            state["in_toolcall"] = True
            _w(f"\n\033[1;33m🔧 [Tool: {tname}]\033[0m \033[36m")
        elif sub == "toolcall_delta":
            decoded = _decode_json_str_chunk(ame.get("delta", ""), state)
            _w(decoded)
        elif sub == "toolcall_end":
            if state.get("in_toolcall"):
                _w("\033[0m\n")
                state["in_toolcall"] = False
                state["esc_pending"] = False
        elif sub == "error":
            err = (ame.get("error") or {}).get("errorMessage") or ame.get("reason") or "Error de modelo"
            _w(f"\n\033[1;31m❌ Error stream Pi: {err}\033[0m\n")
        return

    if etype == "tool_execution_start":
        tname = evt.get("toolName", "tool")
        args = evt.get("args") or {}
        brief = ""
        if isinstance(args, dict):
            brief = str(args.get("command") or args.get("path") or args.get("pattern") or "")[:90]
        suffix = f" ({brief})" if brief else ""
        _w(f"\033[1;34m⚙️  Ejecutando {tname}{suffix}...\033[0m\n")
        return

    if etype == "tool_execution_update":
        cid = evt.get("toolCallId", "")
        txt = _extract_pi_text_blocks(evt.get("partialResult"))
        if txt:
            seen_map = state.setdefault("last_tool_partial", {})
            prev_len = int(seen_map.get(cid, 0))
            if len(txt) > prev_len:
                delta_txt = txt[prev_len:]
                seen_map[cid] = len(txt)
                _w(delta_txt)
        return

    if etype == "tool_execution_end":
        tname = evt.get("toolName", "tool")
        cid = evt.get("toolCallId", "")
        is_err = bool(evt.get("isError", False))
        dur = evt.get("durationMs")
        dur_str = f" ({dur}ms)" if dur is not None else ""
        badge = f"\033[1;31m❌ {tname}{dur_str}\033[0m" if is_err else f"\033[1;32m✓ {tname}{dur_str}\033[0m"
        _w(f"{badge}\n")
        txt = _extract_pi_text_blocks(evt.get("result"))
        seen_len = int(state.get("last_tool_partial", {}).pop(cid, 0))
        if txt and seen_len == 0:
            limit = 1800 if tname in ("bash", "powershell") else 350
            snippet = txt[:limit] + ("..." if len(txt) > limit else "")
            _w(f"\033[90m{snippet}\033[0m\n")
        elif txt and len(txt) > seen_len:
            _w(txt[seen_len:] + "\n")
        return

    if etype == "compaction_start":
        state["in_compaction"] = True
        state["compaction_start_ts"] = time.time()
        state["compaction_count"] = int(state.get("compaction_count", 0)) + 1
        state["round_compactions"] = int(state.get("round_compactions", 0)) + 1
        _w(f"\n\033[1;35m🥧 [Auto-Compaction #{state['compaction_count']} iniciada: {evt.get('reason', 'threshold')}]\033[0m\n")
        return

    if etype == "compaction_end":
        dt_comp = max(0.0, time.time() - float(state.get("compaction_start_ts", time.time())))
        state["in_compaction"] = False
        err_msg = str(evt.get("errorMessage") or "")
        if evt.get("aborted") or err_msg:
            state["consecutive_compaction_errors"] = int(state.get("consecutive_compaction_errors", 0)) + 1
            _w(f"\033[1;31m❌ Auto-Compaction fallida ({dt_comp:.1f}s): {err_msg or 'abortada'}\033[0m\n")
        else:
            state["consecutive_compaction_errors"] = 0
            _w(f"\033[1;32m✓ Contexto compactado cleanly ({dt_comp:.1f}s)\033[0m\n")
        return

    if etype == "turn_end":
        msg = evt.get("message") or {}
        usage = msg.get("usage") or {}
        content = msg.get("content") or []
        has_tool_or_text = any(
            isinstance(b, dict) and b.get("type") in ("text", "toolCall") and (
                b.get("type") == "toolCall" or bool(str(b.get("text", "")).strip())
            )
            for b in content
        )
        think_tail = "\n".join(
            str(b.get("thinking", ""))[-450:]
            for b in content
            if isinstance(b, dict) and b.get("type") == "thinking"
        )
        stop_reason = str(msg.get("stopReason", "") or "")
        err_msg = str(msg.get("errorMessage", "") or "")
        state["last_stop_reason"] = stop_reason
        state["last_error_message"] = err_msg
        state["last_had_tool_or_text"] = has_tool_or_text
        state["last_thinking_tail"] = think_tail
        state["turns_in_round"] = int(state.get("turns_in_round", 0)) + 1
        state["total_turns"] = int(state.get("total_turns", 0)) + 1
        state["in_compaction"] = False
        if stop_reason == "error":
            state["consecutive_api_errors"] = int(state.get("consecutive_api_errors", 0)) + 1
            state["consecutive_length_stops"] = 0
            _w(f"\n\033[1;31m❌ Error en Turno {state.get('turn_idx', 1)}: {err_msg or 'error de modelo'}\033[0m\n")
        elif stop_reason == "length":
            state["consecutive_api_errors"] = 0
            state["consecutive_length_stops"] = int(state.get("consecutive_length_stops", 0)) + 1
            _w(f"\n\033[1;33m⚠️ Turno {state.get('turn_idx', 1)} truncado por límite de salida (stop=length)\033[0m\n")
        else:
            state["consecutive_api_errors"] = 0
            state["consecutive_length_stops"] = 0
        in_t = (
            int(usage.get("input", 0) or 0)
            + int(usage.get("cacheRead", 0) or 0)
            + int(usage.get("cacheWrite", 0) or 0)
        )
        out_t = int(usage.get("output", 0) or 0)
        state["cum_in"] = int(state.get("cum_in", 0)) + in_t
        state["cum_out"] = int(state.get("cum_out", 0)) + out_t
        elapsed = max(0.01, time.time() - float(state.get("turn_start", time.time())))
        tps = out_t / elapsed if out_t > 0 else 0.0
        tot = state["cum_in"] + state["cum_out"]
        _w(
            f"\033[1;36m📊 Turno {state.get('turn_idx', 1)}: +{in_t:,} in / +{out_t:,} out | "
            f"⚡ {tps:.1f} tok/s | Acumulado: {tot:,} tokens\033[0m\n"
        )
        return


def build_pi_followup_prompt(
    round_idx: int,
    score: int,
    failed_items: list[str],
    has_snake_file: bool,
    thinking_leak_detected: bool = False,
) -> str:
    """Build targeted wakeup prompt when Pi exits before passing 100/100."""
    lines = [
        f"[HARNESS ARENA V2 — REANUDACIÓN RONDA {round_idx + 1}]",
    ]
    if thinking_leak_detected:
        lines.append(
            "⚠️ ALERTA CRÍTICA: En el turno anterior dejaste `<tool_call>` o código dentro de tu bloque `<think>` sin cerrarlo con `</think>`, "
            "por eso NO se ejecutó ninguna herramienta y el turno terminó vacío.\n"
            "Piensa máximo 2-3 líneas breves, CIERRA `</think>` de inmediato y ejecuta directamente la llamada real a la herramienta."
        )
    if not has_snake_file:
        lines.append(
            "Aún no existe `./snake.html` en este directorio. Crea `./snake.html` completo ahora usando `write` "
            "y luego ejecuta `python verify_snake.py snake.html`."
        )
        return "\n\n".join(lines)

    lines.append(f"El agente se detuvo pero `./snake.html` sigue con {score}/100 en `verify_snake.py`.")
    if failed_items:
        lines.append("FALLOS PENDIENTES POR CORREGIR:\n" + "\n".join(f"- {f}" for f in failed_items))
    lines.extend([
        "INSTRUCCIONES DE PARCHE QUIRÚRGICO:\n"
        "1. Mantén `<think>` muy corto, cierra `</think>`, y usa `read` (con offset/limit) solo alrededor de las líneas con error.\n"
        "2. Aplica parches pequeños y puntuales con `edit` (NO reescribas todo `snake.html` desde cero con `write`).\n"
        "3. Vuelve a ejecutar `python verify_snake.py snake.html` hasta lograr `100/100`."
    ])
    return "\n\n".join(lines)


def run_pi_agent_benchmark(model_path, max_session_tokens=MAX_TEST_TOKEN_BUDGET):
    """Ejecuta el harness del agente Pi (@earendil-works/pi-coding-agent) en modo no-interactivo."""
    model_name = model_path.name
    print(c_cyan(f"\n========================================================"))
    print(c_yellow(f"🚀 INICIANDO PI CODING AGENT HARNESS: {model_name}"))
    print(c_cyan(f"========================================================"))
    print(f"📦 Tamaño: {get_split_group_size_bytes(model_path) / (1024**3):.2f} GB")
    print(f"🧠 Pi Thinking Budget: High (8,192 tokens)")
    budget_str = f"{max_session_tokens:,} tokens" if max_session_tokens and max_session_tokens > 0 else "Ilimitado (∞ — el agente decide cuándo terminar; Ctrl+C para interrumpir)"
    print(f"🎯 Presupuesto de Sesión: {budget_str}")


    print(c_blue("\n✦ Verificando servidor llama-server en :1234 / iniciando con preset calibrado..."))
    ok, preset_info = start_server_for_model(model_path)
    if not ok:
        if preset_info == "CANCELLED_KEEP_EXISTING":
            return {"interrupted": True, "kept_existing_server": True}
        print(c_red(f"❌ Error al iniciar servidor: {preset_info}"))
        return None

    raw_runtime_ctx = int(preset_info.get("AI_CTX_SIZE", str(MIN_ARENA_CTX_SIZE))) if isinstance(preset_info, dict) else MIN_ARENA_CTX_SIZE
    real_ctx = raw_runtime_ctx if (isinstance(preset_info, dict) and preset_info.get("_reused_existing_server")) else max(MIN_ARENA_CTX_SIZE, raw_runtime_ctx)
    agent_dir, pi_cfg = _ensure_pi_arena_agent_dir(real_ctx)
    print(f"🥧 Compaction Pi sincronizada: ctx={pi_cfg['contextWindow']:,} | reserve={pi_cfg['reserveTokens']:,} | keepRecent={pi_cfg['keepRecentTokens']:,} | maxTurn={pi_cfg['maxTokens']:,}")


    model_safe_dir = RESULTS_DIR / split_base_stem(model_name)
    model_safe_dir.mkdir(parents=True, exist_ok=True)

    # Limpiar archivos de ejecuciones previas para empezar desde workspace limpio
    for old_name in ("snake.html", "stats.json", "pi_session.jsonl"):
        old_p = model_safe_dir / old_name
        try:
            if old_p.exists():
                old_p.unlink()
        except Exception:
            pass
    for old_iter in model_safe_dir.glob("snake_iter_*.html"):
        try:
            old_iter.unlink()
        except Exception:
            pass

    verifier_shim = model_safe_dir / "verify_snake.py"
    lib_dir_posix = str((PROJECT_ROOT / "lib").resolve()).replace("\\", "/")
    verifier_shim.write_text(
        "import sys\n"
        f"sys.path.insert(0, {lib_dir_posix!r})\n"
        "from snake_verifier import main\n"
        "raise SystemExit(main())\n",
        encoding="utf-8",
    )

    pi_prompt = (
        "Eres un ingeniero senior de videojuegos web y diseñador UI trabajando en el harness real ARENA V2.\n"
        "Ya estás ubicado dentro del directorio de trabajo actual (`./`). NO ejecutes `cd /C:/...` ni inspecciones/modifiques `verify_snake.py`; empieza directamente creando `./snake.html` con `write` y valídalo con `python verify_snake.py snake.html`.\n"
        "REGLA CRÍTICA DE FORMATO: Mantén tu `<think>` breve (< 300 palabras), CIERRA siempre `</think>` antes de invocar herramientas y NUNCA escribas código completo ni etiquetas `<tool_call>` dentro de `<think>`. Antes de cada herramienta y tras cada edición/prueba, narra brevemente en español qué archivo vas a tocar, qué cambias y por qué.\n\n"
        "MISIÓN: Construir un juego arcade Snake retro cyberpunk visualmente pulido, jugable y completo en `./snake.html` (HTML + CSS + JS autocontenido, cero dependencias externas).\n\n"
        "REQUISITOS DE CALIDAD VISUAL Y JUGABILIDAD:\n"
        "- Estética cyberpunk/arcade neón limpia y centrada: canvas amplio (ej. 480x480 o responsivo bien proporcionado) con rejilla sutil, bordes luminosos, serpiente con gradiente/brillo y cabeza distinguible, comida animada con resplandor.\n"
        "- HUD claro fuera o encima del canvas (Puntuación actual, Récord, botón de Pausa/P) sin tapar ni amontonarse sobre el tablero.\n"
        "- Pantalla de inicio visible con botón Iniciar clickeable (y que oculte correctamente el overlay al iniciar), pantalla de GAME OVER con puntuación final y botón Reiniciar funcional.\n"
        "- Bucle fluido a velocidad constante (~10-14 FPS con requestAnimationFrame + delta time o setInterval estable), colisión con paredes y autocuerpo.\n"
        "- Controles: Teclado (Flechas + WASD + P/Espacio pausa) y D-Pad táctil responsivo para móvil (`touchstart`/`touchend`) sin tapar el juego.\n"
        "- Extras obligatorios: Récord persistente en `localStorage`, partículas al comer manzana, ligero screen shake al morir y sonidos sintetizados con Web Audio API desbloqueando `audioCtx.resume()` en la interacción del usuario.\n\n"
        "FLUJO OBLIGATORIO DE TRABAJO:\n"
        "1. Crea `./snake.html` completo y bien diseñado usando `write` (cero placeholders).\n"
        "2. Ejecuta `python verify_snake.py snake.html` con `bash` o `powershell`. Ese verificador abre `snake.html` en Chrome/Edge headless real y Node DOM estricto para validar consola JS, IDs del DOM, píxeles en canvas, clic en Iniciar, movimiento ArrowRight/ArrowDown y transición a GAME OVER.\n"
        "3. Si algún check dice `[FAIL]`, usa `read` (con offset/limit en las líneas afectadas) y aplica parches quirúrgicos pequeños con `edit` (NO reescribas todo el archivo desde cero) y vuelve a correr `python verify_snake.py snake.html` hasta lograr `100/100` y exit code `0`.\n"
        "4. Aunque alcances `100/100`, verifica que el layout, canvas y overlays estén limpios y jugables antes de concluir."
    )


    pi_session_file = model_safe_dir / "pi_session.jsonl"

    t0 = time.time()
    import hashlib
    harness_bin = _ensure_harness_python_shims()
    env = os.environ.copy()
    env["LLAMA_BASE_URL"] = "http://127.0.0.1:1234"
    env["PI_OFFLINE"] = "1"
    env["PI_CODING_AGENT_DIR"] = str(agent_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    py_dir = str(Path(sys.executable).resolve().parent)
    extra_paths = [str(harness_bin), py_dir]
    if sys.platform == "win32":
        git_bash_candidates = [
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Git" / "bin",
            Path(r"C:\Program Files\Git\bin"),
            Path(r"C:\Program Files\nodejs"),
            Path.home() / "AppData" / "Roaming" / "npm",
        ]
        extra_paths.extend(str(p) for p in git_bash_candidates if p.exists())
    env["PATH"] = os.pathsep.join(extra_paths) + os.pathsep + env.get("PATH", "")

    has_rg = (harness_bin / "rg").exists() or bool(shutil.which("rg", path=env["PATH"]))
    pi_tools = "read,write,edit,bash,powershell,grep,ls" if has_rg else "read,write,edit,bash,powershell,ls"

    pi_cli_js = Path.home() / "AppData" / "Roaming" / "npm" / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js"
    node_exe = shutil.which("node", path=env["PATH"])
    if sys.platform == "win32" and node_exe and pi_cli_js.exists():
        pi_base_cmd = [node_exe, str(pi_cli_js)]
        use_shell = False
    else:
        pi_bin = shutil.which("pi", path=env["PATH"]) or "pi"
        pi_base_cmd = [pi_bin]
        use_shell = (sys.platform == "win32")

    pi_model_id = "localmodel"
    pi_models_cfg = Path.home() / ".pi" / "agent" / "models.json"
    if pi_models_cfg.is_file():
        try:
            cfg = json.loads(pi_models_cfg.read_text(encoding="utf-8", errors="ignore"))
            local_models = cfg.get("providers", {}).get("local", {}).get("models", [])
            ids = [m.get("id") for m in local_models if isinstance(m, dict) and m.get("id")]
            if "localmodel" in ids:
                pi_model_id = "localmodel"
            elif "local" in ids:
                pi_model_id = "local"
            elif ids:
                pi_model_id = ids[0]
        except Exception:
            pass

    pi_common_args = [
        "--provider", "local",
        "--model", pi_model_id,
        "--mode", "json",
        "--thinking", "high",
        "--tools", pi_tools,
        "--no-extensions",
        "--no-mcp",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-context-files",
        "--session", str(pi_session_file),
        "--approve",
    ]

    max_pi_wall_seconds = int(os.environ.get("AI_ARENA_PI_TIMEOUT", "0") or 0)
    max_pi_wakeups = int(os.environ.get("AI_ARENA_PI_MAX_ROUNDS", "6") or 6)
    max_pi_turns_per_round = int(os.environ.get("AI_ARENA_PI_MAX_TURNS_ROUND", "12") or 0)
    max_pi_total_turns = int(os.environ.get("AI_ARENA_PI_MAX_TURNS", "24") or 0)
    max_no_progress_turns = int(os.environ.get("AI_ARENA_PI_STALL_TURNS", "4") or 0)
    max_compactions_per_round = int(os.environ.get("AI_ARENA_PI_MAX_COMPACTIONS", "2") or 0)
    interrupted_by_user = False
    out_file = model_safe_dir / "snake.html"
    stream_state: dict = {"cum_in": 0, "cum_out": 0, "total_turns": 0}
    round_idx = 1
    current_prompt = pi_prompt
    prev_fingerprint = None
    stagnation_count = 0
    no_score_gain_rounds = 0
    best_score = -1
    best_code = ""
    best_passed: list[str] = []
    best_failed: list[str] = []

    def _file_sha1(path: Path) -> str:
        if not path.exists():
            return ""
        return hashlib.sha1(path.read_bytes()).hexdigest()[:12]

    print(c_green("\n✦ Lanzando agente Pi (Arena V2 Real Harness) con streaming token-a-token en vivo...\n"))
    try:
        while round_idx <= max_pi_wakeups:
            if round_idx > 1:
                print(c_yellow(f"\n🔁 [HARNESS WAKEUP RONDA {round_idx}/{max_pi_wakeups}] Reanudando sesión Pi para corregir fallos pendientes..."))

            proc = None
            stderr_thread = None
            stdout_thread = None
            round_cmd = pi_base_cmd + pi_common_args + ["-p", current_prompt]
            stream_state["last_had_tool_or_text"] = True
            stream_state["last_thinking_tail"] = ""
            stream_state["turns_in_round"] = 0
            stream_state["consecutive_api_errors"] = 0
            stream_state["consecutive_length_stops"] = 0
            stream_state["round_compactions"] = 0
            stream_state["in_compaction"] = False
            last_code_hash = _file_sha1(out_file)
            turns_without_code_change = 0
            last_compaction_heartbeat = 0.0
            hit_limit = False
            round_aborted = False
            try:
                proc = subprocess.Popen(
                    round_cmd,
                    cwd=str(model_safe_dir),
                    env=env,
                    shell=use_shell,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=1,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )

                def _drain_stderr():
                    if not proc or not proc.stderr:
                        return
                    for err_line in proc.stderr:
                        clean_err = err_line.rstrip()
                        if clean_err:
                            print(c_yellow(f"[pi stderr] {clean_err}"))

                stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
                stderr_thread.start()

                eof_sentinel = object()
                line_queue: queue.Queue = queue.Queue()

                def _drain_stdout():
                    try:
                        if proc and proc.stdout:
                            for raw_l in proc.stdout:
                                line_queue.put(raw_l)
                    finally:
                        line_queue.put(eof_sentinel)

                stdout_thread = threading.Thread(target=_drain_stdout, daemon=True)
                stdout_thread.start()

                while True:
                    try:
                        raw_line = line_queue.get(timeout=4.0)
                    except queue.Empty:
                        if stream_state.get("in_compaction"):
                            now = time.time()
                            if now - last_compaction_heartbeat >= 15.0:
                                dt_comp = int(now - float(stream_state.get("compaction_start_ts", now)))
                                print(c_yellow(f"⏳ [Auto-Compaction {dt_comp}s]: {_query_slot_progress()}..."), flush=True)
                                last_compaction_heartbeat = now
                        if proc.poll() is not None and line_queue.empty():
                            break
                        continue

                    if raw_line is eof_sentinel:
                        break

                    if isinstance(raw_line, str):
                        line = raw_line.strip()
                        if line:
                            try:
                                evt = json.loads(line)
                                if isinstance(evt, dict):
                                    render_pi_json_event(evt, stream_state)
                                    if evt.get("type") == "turn_end":
                                        cur_code_hash = _file_sha1(out_file)
                                        if cur_code_hash and cur_code_hash != last_code_hash:
                                            turns_without_code_change = 0
                                            last_code_hash = cur_code_hash
                                        else:
                                            turns_without_code_change += 1
                            except json.JSONDecodeError:
                                print(raw_line, end="", flush=True)

                    elapsed = time.time() - t0
                    if max_pi_wall_seconds > 0 and elapsed >= max_pi_wall_seconds:
                        print(c_yellow(f"\n⚠️ Timeout de Pi alcanzado ({max_pi_wall_seconds}s); deteniendo sesión de forma segura..."))
                        proc.terminate()
                        hit_limit = True
                        break
                    tot_stream = int(stream_state.get("cum_in", 0)) + int(stream_state.get("cum_out", 0))
                    if max_session_tokens and max_session_tokens > 0 and tot_stream >= max_session_tokens:
                        print(c_yellow(f"\n⚠️ Presupuesto máximo de {max_session_tokens:,} tokens alcanzado en Pi; deteniendo sesión..."))
                        proc.terminate()
                        hit_limit = True
                        break
                    if int(stream_state.get("consecutive_api_errors", 0)) >= 2:
                        print(c_red("\n⚠️ Abortando ronda: 2 errores API consecutivos (ej. contexto excedido o falla repetida)."))
                        proc.terminate()
                        round_aborted = True
                        break
                    if int(stream_state.get("consecutive_compaction_errors", 0)) >= 2:
                        print(c_red("\n⚠️ Abortando sesión: Auto-Compaction falló 2 veces seguidas."))
                        proc.terminate()
                        hit_limit = True
                        break
                    if int(stream_state.get("consecutive_length_stops", 0)) >= 2:
                        print(c_yellow("\n⚠️ Abortando ronda: 2 turnos consecutivos truncados por longitud (stop=length)."))
                        proc.terminate()
                        round_aborted = True
                        break
                    if max_compactions_per_round > 0 and int(stream_state.get("round_compactions", 0)) > max_compactions_per_round:
                        print(c_yellow(f"\n⚠️ Abortando ronda: más de {max_compactions_per_round} compactaciones sin cerrar la tarea."))
                        proc.terminate()
                        round_aborted = True
                        break
                    if max_no_progress_turns > 0 and turns_without_code_change >= max_no_progress_turns:
                        print(c_yellow(f"\n⚠️ Abortando ronda: {turns_without_code_change} turnos consecutivos sin modificar snake.html."))
                        proc.terminate()
                        round_aborted = True
                        break
                    if max_pi_turns_per_round > 0 and int(stream_state.get("turns_in_round", 0)) >= max_pi_turns_per_round:
                        print(c_yellow(f"\n⚠️ Límite de {max_pi_turns_per_round} turnos en ronda {round_idx} alcanzado; cerrando ronda."))
                        proc.terminate()
                        round_aborted = True
                        break
                    if max_pi_total_turns > 0 and int(stream_state.get("total_turns", 0)) >= max_pi_total_turns:
                        print(c_yellow(f"\n⚠️ Límite total de {max_pi_total_turns} turnos alcanzado en Arena V2; finalizando sesión."))
                        proc.terminate()
                        hit_limit = True
                        break

                if proc and proc.poll() is None:
                    try:
                        proc.wait(timeout=10)
                    except Exception:
                        proc.kill()
                if stdout_thread:
                    stdout_thread.join(timeout=2)
                if stderr_thread:
                    stderr_thread.join(timeout=2)
            except KeyboardInterrupt:
                interrupted_by_user = True
                print(c_yellow("\n\033[0m⏹️ Interrupción manual (Ctrl+C): cerrando agente Pi y guardando resultados/alcancía actuales..."))
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            except Exception as e:
                print(c_red(f"Error ejecutando Pi: {e}"))
            finally:
                sys.stdout.write("\033[0m")
                sys.stdout.flush()
                if proc:
                    for pipe in (proc.stdout, proc.stderr):
                        try:
                            if pipe:
                                pipe.close()
                        except Exception:
                            pass
                if proc and proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass

            prev_best_score = best_score
            code_str = out_file.read_text(encoding="utf-8", errors="ignore") if out_file.exists() else ""
            score, _, passed, failed = evaluate_code_deep(code_str)
            if score >= best_score and code_str:
                best_score = score
                best_code = code_str
                best_passed = passed
                best_failed = failed

            if round_idx > 1:
                if score > prev_best_score:
                    no_score_gain_rounds = 0
                else:
                    no_score_gain_rounds += 1

            if interrupted_by_user or hit_limit or score == 100:
                if score == 100:
                    print(c_green(f"\n🎉 ¡Pi completó snake.html con 100/100 en ronda {round_idx}!"))
                break

            cur_hash = hashlib.sha1(code_str.encode("utf-8", errors="ignore")).hexdigest()[:12]
            cur_fp = (score, cur_hash)
            if prev_fingerprint == cur_fp:
                stagnation_count += 1
            else:
                stagnation_count = 0
            prev_fingerprint = cur_fp

            thinking_tail = str(stream_state.get("last_thinking_tail", ""))
            leak_detected = (not stream_state.get("last_had_tool_or_text", True)) or ("<tool_call>" in thinking_tail) or ("</function>" in thinking_tail)

            if stagnation_count >= 2 or no_score_gain_rounds >= 2:
                print(c_yellow(f"\n⚠️ Pi no mejoró la puntuación tras múltiples intentos (score actual: {score}/100, mejor: {best_score}/100). Finalizando sesión."))
                break
            if round_aborted and not code_str.strip():
                print(c_yellow("\n⚠️ Pi no logró generar snake.html tras el aborto de ronda. Finalizando sesión."))
                break
            if round_idx >= max_pi_wakeups:
                break

            current_prompt = build_pi_followup_prompt(
                round_idx=round_idx,
                score=score,
                failed_items=failed,
                has_snake_file=bool(code_str.strip()),
                thinking_leak_detected=leak_detected,
            )
            round_idx += 1
    finally:
        _finalize_server_for_run(preset_info)
        try:
            if verifier_shim.exists():
                verifier_shim.unlink()
        except Exception:
            pass


    t_total = time.time() - t0

    pi_in_tokens = 0
    pi_out_tokens = 0
    pi_total_tokens = 0
    pi_speed = 0.0
    if pi_session_file.exists():
        pi_info = parse_pi_session_file(pi_session_file, query_type="arena_pi", model_override=model_name)
        if pi_info:
            pi_in_tokens = int(pi_info.get("input_tokens", 0) or 0)
            pi_out_tokens = int(pi_info.get("output_tokens", 0) or 0)
            pi_total_tokens = pi_in_tokens + pi_out_tokens
            if pi_out_tokens > 0 and t_total > 0:
                pi_speed = pi_out_tokens / t_total
            try:
                save_res = record_session_delta(
                    pi_info["session_id"],
                    pi_in_tokens,
                    pi_out_tokens,
                    query_type="arena_pi",
                    model=model_name,
                    timestamp=pi_info.get("last_timestamp"),
                )
                if save_res.get("recorded"):
                    print(c_green(f"💸 Alcancía (Pi): +${save_res['delta_savings']:.4f} USD ({pi_in_tokens:,} in / {pi_out_tokens:,} out) -> Total ${save_res['total_savings']:.2f} USD"))
            except Exception:
                pass
    try:
        sync_all_sessions(quiet=True)
    except Exception:
        pass


    if best_code and best_score >= 0:
        cur_text = out_file.read_text(encoding="utf-8", errors="ignore") if out_file.exists() else ""
        cur_score, _, cur_p, cur_f = evaluate_code_deep(cur_text)
        if cur_score < best_score:
            out_file.write_text(best_code, encoding="utf-8")
            score, passed, failed = best_score, best_passed, best_failed
        else:
            score, passed, failed = cur_score, cur_p, cur_f
    else:
        code_str = out_file.read_text(encoding="utf-8", errors="ignore") if out_file.exists() else ""
        score, _, passed, failed = evaluate_code_deep(code_str)


    print(f"\n🏆 Puntuación Final alcanzada por Pi: {c_yellow(f'{score}/100')}")
    for p in passed:
        print(c_green(f"   ✓ {p}"))
    for f in failed:
        print(c_red(f"   ❌ {f}"))


    bench_res = {
        "model": model_name,
        "harness_version": ARENA_TRACK,
        "mode": "pi",
        "interrupted": interrupted_by_user,
        "size_gb": round(get_split_group_size_bytes(model_path) / (1024**3), 2),
        "tokens": pi_total_tokens,
        "input_tokens": pi_in_tokens,
        "output_tokens": pi_out_tokens,
        "time_s": round(t_total, 2),
        "speed": round(pi_speed, 2),
        "score": score,
        "disqualified": False,
        "disqualified_reason": "",
        "passed_checks": passed,
        "failed_checks": failed,
        "iterations": round_idx,
        "out_file": str(out_file),
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        with open(model_safe_dir / "stats.json", "w", encoding="utf-8") as sf:
            json.dump(bench_res, sf, indent=2)
    except Exception:
        pass
    return bench_res


def run_single_shot_benchmark(model_path):
    """Ejecuta una única pasada rápida sin iteraciones."""
    return run_loop_engineering_benchmark(
        model_path,
        max_session_tokens=STANDARD_MAX_TOKENS,
        max_iterations=1,
        mode_label="single",
    )


def print_and_save_leaderboard(results):
    if not results: return
    results.sort(key=lambda x: (not x.get("disqualified", False), x["score"], x.get("speed", 0)), reverse=True)


    header = f"\n{c_blue('╔════════════════════════════════════════════════════════════════════════════════════════════════╗')}\n"
    header += f"{c_blue('║')} {c_yellow(f'🏆 LEADERBOARD ARENA {ARENA_TRACK.upper()} DE MODELOS LOCALES (CHROME CDP + DOM HARNESS)')}           {c_blue('║')}\n"
    header += f"{c_blue('╠════════════════════════════════════════════════════════════════════════════════════════════════╣')}\n"
    print(header, end="")


    print(f"{'Pos':<4} | {'Modelo':<30} | {'Calidad':<14} | {'Iter':<5} | {'Tokens':<9} | {'Velocidad':<11} | {'Tiempo':<8}")
    print("-" * 102)


    md_lines = [
        f"# 🏆 Leaderboard Arena {ARENA_TRACK.upper()} de Modelos Locales (Loop Engineering & Browser DOM Harness)",
        "",
        "| Pos | Modelo | Estado / Puntuación | Modo | Iteraciones | Tokens Sesión | Velocidad Media | Tiempo Total | Archivo Generado |",
        "|:---:|:---|:---:|:---:|:---:|:---:|:---:|:---:|:---|"
    ]


    rel_dir = "arena_v2" if ARENA_TRACK == "v2" else "arena"
    for idx, r in enumerate(results, 1):
        m_short = r["model"][:28]
        speed_str = f"{r.get('speed', 0):.2f} t/s" if r.get('speed', 0) > 0 else "N/A"
        time_str = f"{r['time_s']:.1f} s"
        is_disq = bool(r.get("disqualified", False))
        score_str = "DESCALIF (0)" if is_disq else f"{r['score']}/100"
        padded_score = f"{score_str:<14}"
        score_colored = c_red(padded_score) if is_disq else c_yellow(padded_score)
        iters_str = str(r.get("iterations", 1))
        tokens_str = f"{r.get('tokens', 0):,}"
        mode_str = str(r.get("mode", "loop"))


        print(f"{idx:<4} | {m_short:<30} | {score_colored} | {iters_str:<5} | {tokens_str:<9} | {c_green(f'{speed_str:<11}')} | {time_str:<8}")


        rel_path = f"benchmarks/{rel_dir}/{Path(r['out_file']).parent.name}/snake.html"
        md_score = f"🚫 **DESCALIFICADO (0/100)** — {r.get('disqualified_reason', 'Bucle repetitivo')}" if is_disq else f"**{r['score']}/100**"
        md_lines.append(f"| {idx} | **{r['model']}** | {md_score} | {mode_str} | {iters_str} | {tokens_str} | {speed_str} | {time_str} | [{Path(r['out_file']).name}]({rel_path}) |")


    print(c_blue("╚════════════════════════════════════════════════════════════════════════════════════════════════╝\n"))


    md_file = RESULTS_DIR / "LEADERBOARD.md"
    with open(md_file, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")
    print(c_green(f"📊 Tabla guardada en Markdown: {md_file}"))


def _detect_local_gpu_label() -> str:
    hw_mode = os.environ.get("AI_HARDWARE_MODE", "").strip().upper()
    if hw_mode == "INTEL":
        return "Intel Core Ultra iGPU (Vulkan/OpenCL)"
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
        if out:
            return out.splitlines()[0].strip()
    except Exception:
        pass
    if hw_mode:
        return f"Local {hw_mode}"
    return "AMD RX 6600 / Local GPU"


def print_and_save_vals_leaderboard(results: list[dict]) -> None:
    VALS_RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    all_runs: list[dict] = []
    for stats_path in sorted(VALS_RESULTS_DIR.glob("*/stats.json")):
        try:
            all_runs.append(json.loads(stats_path.read_text(encoding="utf-8")))
        except Exception:
            pass
    if not all_runs and results:
        all_runs = results
    if not all_runs:
        return

    all_runs.sort(
        key=lambda x: (x.get("overall_score", 0.0), x.get("intelligence_index", 0.0), x.get("avg_tps", 0.0)),
        reverse=True,
    )

    print(f"\n{c_blue('╔══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════╗')}")
    print(f"{c_blue('║')} {c_yellow('📊 VALS LOCAL INDEX & PUNTAJE GENERAL (ARTIFICIAL ANALYSIS + VENDING CAPITAL SIM <= 32GB)')}                                     {c_blue('║')}")
    print(f"{c_blue('╠══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════╣')}")
    print(
        f"{'#':<3} | {'Modelo':<24} | {'General':<7} | {'Vals':<5} | {'Cód':<4} | {'Mat':<4} | "
        f"{'Raz':<4} | {'Red':<4} | {'Con':<4} | {'JSON':<4} | {'Cap($)':<7} | {'In/Out Tok':<12} | {'$1/$5':<7} | {'tok/s':<7}"
    )
    print("-" * 130)

    md_lines = [
        "# 📊 Vals Local Index & Puntaje General (ai-cli)",
        "",
        "| # | Modelo | Cuantizador | Puntaje General | Vals Index | Capital ($500→$) | In/Out Tokens | Costo Sim ($1/$5) | Velocidad | Hardware |",
        "|:---:|:---|:---|---:|---:|---:|---:|---:|---:|:---|",
    ]
    for idx, r in enumerate(all_runs, 1):
        ds = r.get("domain_scores", {})
        name = str(r.get("model", ""))
        overall = float(r.get("overall_score", 0.0))
        intel = float(r.get("intelligence_index", 0.0))
        tps = float(r.get("avg_tps", 0.0))
        in_t = int(r.get("total_input_tokens", 0) or 0)
        out_t = int(r.get("total_output_tokens", 0) or 0)
        cost = float(r.get("simulated_cost_usd_1_5", 0.0) or 0.0)
        nw = r.get("vending_net_worth_usd")
        nw_str = f"${nw:.0f}" if nw is not None else "N/A"
        tok_str = f"{in_t//1000}k/{out_t//1000}k" if (in_t + out_t) >= 2000 else f"{in_t}/{out_t}"
        qzr = str(r.get("quantizer", "upstream"))
        print(
            f"{idx:<3} | {name[:24]:<24} | {c_yellow(f'{overall:>6.1f}')}  | {intel:>5.1f} | "
            f"{ds.get('code', 0):>3.0f}% | {ds.get('math', 0):>3.0f}% | {ds.get('reasoning', 0):>3.0f}% | "
            f"{ds.get('writing', 0):>3.0f}% | {ds.get('knowledge', 0):>3.0f}% | {ds.get('agentic', 0):>3.0f}% | "
            f"{nw_str:>7} | {tok_str:<12} | ${cost:<6.3f} | {c_green(f'{tps:>5.1f}')}"
        )
        md_lines.append(
            f"| {idx} | **{name}** | `{qzr}` | **{overall:.1f}** | {intel:.1f} | {nw_str} | "
            f"{in_t:,} / {out_t:,} | ${cost:.5f} | {tps:.1f} tok/s | {r.get('gpu_measured', 'local')} |"
        )
    print(c_blue("╚══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════╝\n"))

    lb_file = VALS_RESULTS_DIR / "VALS_LEADERBOARD.md"
    lb_file.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(c_green(f"📊 Leaderboard Vals guardado en: {lb_file}"))


def run_vals_benchmark(
    model_path: Path,
    push_portal_url: str = "",
    portal_key: str = "",
    stream_tokens: bool = True,
    on_exists: str = "ask",
    confirm_timeout: int = 15,
) -> dict:
    """Run 24-task Vals suite + Vending Capital Simulation with live token streaming."""
    if not VALS_SUITE_FILE.exists():
        print(c_red(f"❌ No existe {VALS_SUITE_FILE}"))
        return {"model": model_path.name, "score": 0, "time_s": 0.0, "tokens": 0, "speed": 0.0}

    local_preset = load_preset_for_model(model_path.name)
    repo_hint = str(local_preset.get("MODEL_REPO", "") or "")
    slug, _, quant_name, quantizer = resolve_model_identity(model_path.name, model_path.name, hf_repo=repo_hint)

    if on_exists != "overwrite":
        existing_rec: dict | None = None
        if push_portal_url:
            existing_rec = check_existing_benchmark_on_portal(push_portal_url, slug)
        if existing_rec is None:
            local_stats_file = VALS_RESULTS_DIR / split_base_stem(model_path.name) / "stats.json"
            if local_stats_file.exists():
                try:
                    st = json.loads(local_stats_file.read_text(encoding="utf-8"))
                    existing_rec = {
                        "slug": slug,
                        "updated_at": st.get("timestamp", "local"),
                        "measurement_source": "local_vals_stats",
                        "quants": [
                            {
                                "quant_name": quant_name,
                                "quantizer": quantizer,
                                "gguf_file": model_path.name,
                                "hf_repo": repo_hint,
                            }
                        ],
                    }
                except Exception:
                    existing_rec = None
        if existing_rec is not None:
            matches = find_matching_quant_labels(existing_rec, quant_name, quantizer)
            decision = prompt_existing_benchmark(
                slug=slug,
                existing=existing_rec,
                matches=matches,
                wait_seconds=confirm_timeout,
                on_exists=on_exists,
            )
            if decision == "cancel":
                return {
                    "model": model_path.name,
                    "score": 0,
                    "time_s": 0.0,
                    "tokens": 0,
                    "speed": 0.0,
                    "interrupted": True,
                    "cancelled": True,
                }
            if decision == "skip":
                return {
                    "model": model_path.name,
                    "score": 0,
                    "time_s": 0.0,
                    "tokens": 0,
                    "speed": 0.0,
                    "skipped_existing": True,
                }

    os.environ["AI_ARENA_UNLIMITED_THINKING"] = "1"
    try:
        ok, preset_or_err = start_server_for_model(model_path)
    finally:
        os.environ.pop("AI_ARENA_UNLIMITED_THINKING", None)
    if not ok:
        if preset_or_err == "CANCELLED_KEEP_EXISTING":
            return {"model": model_path.name, "score": 0, "time_s": 0.0, "tokens": 0, "speed": 0.0, "kept_existing_server": True}
        print(c_red(f"❌ Error iniciando servidor para {model_path.name}: {preset_or_err}"))
        return {"model": model_path.name, "model_name": model_path.name, "score": 0, "overall_score": 0.0, "intelligence_index": 0.0, "time_s": 0.0, "tokens": 0, "speed": 0.0}

    preset = preset_or_err if isinstance(preset_or_err, dict) else {}
    reused_server = bool(preset.get("_reused_existing_server"))
    tasks = json.loads(VALS_SUITE_FILE.read_text(encoding="utf-8"))
    size_bytes = get_split_group_size_bytes(model_path)
    est_vram_8k_mib = (size_bytes / (1024 * 1024)) * 1.05 + 750.0
    gpu_label = _detect_local_gpu_label()
    hw_profile = detect_local_hardware_profile(gpu_label)
    repo_str = str(preset.get("MODEL_REPO", "") or "")
    quantizer = infer_quantizer(repo_str, model_path.name)
    fits_32_str = c_green("✓ Cabe en <=32GB") if (est_vram_8k_mib / 1024.0) <= 32.0 else c_red("✗ Excede 32GB")

    print(c_blue("\n╔══════════════════════════════════════════════════════════════════════════════════╗"))
    print(c_blue("║") + c_yellow(" ⚔️  VALS MULTI-DOMAIN BENCHMARK + SIMULADOR CAPITAL ($500 USD) — LIVE TUI       ") + c_blue("║"))
    print(c_blue("╠══════════════════════════════════════════════════════════════════════════════════╣"))
    print(f"  📦 Modelo:      {c_bold(model_path.name)} ({size_bytes / (1024**3):.2f} GB) · Cuantizador: {c_cyan(quantizer)}")
    print(f"  🖥️  Hardware:    {gpu_label} ({hw_profile['memory_bandwidth_gbps']} GB/s · RAM {hw_profile['system_ram_gb']} GB) · {fits_32_str}")
    stem = split_base_stem(model_path.name)
    out_dir = VALS_RESULTS_DIR / stem
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"  💲 Economía:    Simulación API $1.00 / 1M Input · $5.00 / 1M Output + {len(tasks) + 1} pruebas (incl. Snake HTML5 & Pensamiento libre)")
    print(c_blue("╚══════════════════════════════════════════════════════════════════════════════════╝"))

    tui = StreamingValsConsole(
        model_label=model_path.name,
        hardware_label=gpu_label,
        total_tasks=len(tasks) + 1,
        stream_tokens=stream_tokens,
    )

    try:
        vals_res = run_vals_suite_live(
            "http://127.0.0.1:1234",
            tasks,
            vram_total_8k_mib=est_vram_8k_mib,
            include_vending_sim=True,
            stream_tokens=stream_tokens,
            console=tui,
            artifacts_dir=out_dir,
        )
    except KeyboardInterrupt:
        print(c_yellow("\n⚠️ Evaluación Vals interrumpida por el usuario."))
        return {"model": model_path.name, "score": 0, "time_s": 0.0, "tokens": 0, "speed": 0.0, "interrupted": True}
    finally:
        if not reused_server:
            kill_server()

    hw_profile["run_duration_s"] = vals_res["elapsed_s"]

    summary_record = {
        "model": model_path.name,
        "stem": stem,
        "quantizer": quantizer,
        "hf_repo": repo_str,
        "mode": "vals",
        "gpu_measured": gpu_label,
        "hardware_profile": hw_profile,
        "fits_32gb_envelope": (est_vram_8k_mib / 1024.0) <= 32.0,
        "overall_score": vals_res["overall_score"],
        "intelligence_index": vals_res["intelligence_index"],
        "score": vals_res["overall_score"],
        "eval_pass_rate": vals_res["eval_pass_rate"],
        "eval_json_valid_rate": vals_res["eval_json_valid_rate"],
        "eval_code_pass_rate": vals_res["eval_code_pass_rate"],
        "domain_scores": vals_res["domain_scores"],
        "avg_tps": vals_res["avg_tps"],
        "speed": vals_res["avg_tps"],
        "pp512_tps": vals_res["pp512_tps"],
        "ttft_ms": vals_res["ttft_ms"],
        "total_input_tokens": vals_res["total_input_tokens"],
        "total_output_tokens": vals_res["total_output_tokens"],
        "total_reasoning_tokens": vals_res["total_reasoning_tokens"],
        "simulated_cost_usd_1_5": vals_res["simulated_cost_usd_1_5"],
        "vending_net_worth_usd": vals_res.get("vending_net_worth_usd"),
        "vending_roi_pct": vals_res.get("vending_roi_pct"),
        "total_tokens": vals_res["total_tokens"],
        "tokens": vals_res["total_tokens"],
        "time_s": vals_res["elapsed_s"],
        "passed_count": vals_res["passed_count"],
        "total_count": vals_res["total_count"],
        "eval_tasks_detail": vals_res["eval_tasks_detail"],
        "measured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    stats_file = out_dir / "stats.json"
    stats_file.write_text(json.dumps(summary_record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"\n  {c_bold('Resultados por Área (7 Dominios):')}")
    for dom_k, dom_label in DOMAIN_LABELS.items():
        sc = vals_res["domain_scores"].get(dom_k, 0.0)
        print(f"    • {dom_label:<25}: {c_yellow(f'{sc:5.1f}%')}")
    if vals_res.get("vending_net_worth_usd") is not None:
        print(
            f"    • {c_cyan('Patrimonio Vending Sim'):<25}: ${vals_res['vending_net_worth_usd']:.2f} "
            f"(ROI {vals_res.get('vending_roi_pct', 0.0):+.1f}% desde $500.00)"
        )
    cost_disp = f"${vals_res['simulated_cost_usd_1_5']:.5f}"
    print(
        f"\n  🔢 {c_bold('Tokens')}: {vals_res['total_input_tokens']:,} in · {vals_res['total_output_tokens']:,} out "
        f"(💭 {vals_res['total_reasoning_tokens']:,} thinking) │ "
        f"💲 {c_bold('Costo Simulado ($1/$5)')}: {c_green(cost_disp)} │ "
        f"⏱ {vals_res['elapsed_s']:.1f}s (TTFT med {vals_res['ttft_ms']:.0f}ms)"
    )
    print(
        f"  🏆 {c_bold('Vals Intelligence Index')}: {c_cyan(str(vals_res['intelligence_index']) + '/100')} | "
        f"{c_bold('Puntaje General')}: {c_green(str(vals_res['overall_score']) + '/100')} | "
        f"{c_bold('Velocidad Media')}: {vals_res['avg_tps']:.1f} tok/s"
    )

    if push_portal_url:
        payload = build_portal_payload(
            model_name=model_path.name,
            gguf_file=model_path.name,
            file_size_bytes=size_bytes,
            preset=preset,
            vals_summary=vals_res,
            gpu_measured=gpu_label,
            hf_repo=repo_str,
            quantizer=quantizer,
            hardware_profile=hw_profile,
        )
        try:
            print(c_cyan(f"\n🌐 Enviando resultados a {push_portal_url.rstrip('/')}/api/benchmarks/submit ..."))
            resp = push_vals_to_portal(payload, portal_url=push_portal_url, api_key=portal_key)
            print(c_green(f"✅ Publicado en AI-Portal ({resp.get('action', 'ok')}): {resp.get('intelligence_url', push_portal_url)}"))
        except Exception as exc:
            print(c_red(f"❌ No se pudo enviar a AI-Portal ({push_portal_url}): {exc}"))

    return summary_record


def repush_saved_vals(model_path: Path, push_portal_url: str, portal_key: str = "") -> bool:
    """Re-upload previously saved stats.json from benchmarks/vals_results/ to AI-Portal."""
    stem = split_base_stem(model_path.name)
    stats_file = VALS_RESULTS_DIR / stem / "stats.json"
    if not stats_file.exists():
        print(c_yellow(f"⚠️ No hay resultados Vals guardados para {model_path.name} ({stats_file})"))
        return False
    saved = json.loads(stats_file.read_text(encoding="utf-8"))
    dom = saved.get("domain_scores") or {}
    saved.setdefault("eval_json_valid_rate", round(float(dom.get("agentic", 0.0)) / 100.0, 4))
    saved.setdefault("eval_code_pass_rate", round(float(dom.get("code", 0.0)) / 100.0, 4))
    preset = load_preset_for_model(model_path.name)
    size_bytes = get_split_group_size_bytes(model_path)
    gpu_label = str(saved.get("gpu_measured") or _detect_local_gpu_label())
    payload = build_portal_payload(
        model_name=model_path.name,
        gguf_file=model_path.name,
        file_size_bytes=size_bytes,
        preset=preset,
        vals_summary=saved,
        gpu_measured=gpu_label,
    )
    target_url = push_portal_url or DEFAULT_PORTAL_URL
    print(c_cyan(f"🌐 Re-enviando resultados guardados de {model_path.name} a {target_url.rstrip('/')}/api/benchmarks/submit ..."))
    resp = push_vals_to_portal(payload, portal_url=target_url, api_key=portal_key)
    print(c_green(f"✅ Publicado en AI-Portal ({resp.get('action', 'ok')}): {resp.get('intelligence_url', target_url)}"))
    return True


def resolve_arena_mode_runner(mode_opt: str | None, track: str = "v2") -> str:
    """Resolve user/CLI mode selection into canonical runner: 'pi', 'loop', 'single', or 'vals'."""
    raw = (mode_opt or "").strip().lower()
    if raw in ("4", "vals", "intelligence", "artificial-analysis"):
        return "vals"
    if raw in ("pi", "agent", "v2"):
        return "pi"
    if raw in ("loop", "tdd"):
        return "loop"
    if raw in ("3", "single", "single-shot"):
        return "single"
    if track == "v2":
        if raw in ("", "1"):
            return "pi"
        if raw == "2":
            return "loop"
        return "pi"
    # Legacy v1 ordering
    if raw == "2":
        return "pi"
    return "loop"


def main():
    import argparse
    parser = argparse.ArgumentParser(description="AI Arena v2: Torneo de Modelos Locales")
    parser.add_argument("--model", type=str, default=None, help="Nombre o substring del modelo a evaluar")
    parser.add_argument("--suite", type=str, choices=["arena", "vals"], default="arena", help="Suite: arena (Snake CDP [default]) o vals (Multi-Dominio tipo Artificial Analysis)")
    parser.add_argument("--mode", type=str, choices=["1", "2", "3", "4", "pi", "loop", "single", "vals"], default=None, help="Modo: 1/pi=Agente Pi, 2/loop=Loop TDD, 3/single=Single-Shot, 4/vals=Vals Multi-Domain Index")
    parser.add_argument("--push-portal", nargs="?", const=DEFAULT_PORTAL_URL, default="", help=f"Publicar métricas Vals al servidor AI-Portal (default: {DEFAULT_PORTAL_URL})")
    parser.add_argument("--repush-vals", action="store_true", help="Re-enviar último stats.json guardado de benchmarks/vals_results/ sin re-ejecutar prompts")
    parser.add_argument("--no-stream", action="store_true", help="Ocultar el streaming token-a-token en vivo en modo Vals")
    parser.add_argument("--portal-key", type=str, default=os.environ.get("AI_PORTAL_INGEST_KEY", ""), help="API key opcional para --push-portal")
    parser.add_argument("--on-exists", choices=["ask", "skip", "overwrite"], default="ask", help="Si el benchmark ya existe en AI-Portal/local: ask (espera 15s), skip o overwrite")
    parser.add_argument("--force", action="store_true", help="Atajo para --on-exists overwrite (repetir sin preguntar)")
    parser.add_argument("--confirm-timeout", type=int, default=15, help="Segundos de espera para confirmar si repetir un benchmark existente (default: 15)")
    parser.add_argument("--track", type=str, choices=["v2", "v1"], default="v2", help="Track de Arena (v2=Real Agent + Chrome CDP [default], v1=legacy)")
    parser.add_argument("--max-tokens", type=int, default=MAX_TEST_TOKEN_BUDGET, help="Presupuesto máximo de tokens por sesión (0 = ilimitado estilo TUI [default])")
    parser.add_argument("--all", action="store_true", help="Correr todos los modelos instalados")
    parser.add_argument("--pending", "--sin-benchmark", "--untested", action="store_true", help="Correr únicamente modelos que no tienen benchmark")
    parser.add_argument("--completed", "--con-benchmark", action="store_true", help="Correr únicamente modelos que ya tienen benchmark")
    parser.add_argument("--replace-server", action="store_true", help="Detener automáticamente un servidor llama-server activo si tiene otro modelo")
    args = parser.parse_args()

    if args.replace_server:
        os.environ["AI_ARENA_REPLACE_SERVER"] = "1"

    set_arena_track(args.track)


    models = find_available_models()
    if not models:
        print(c_red("❌ No se encontraron modelos en la carpeta models/"))
        sys.exit(1)


    # Clasificar modelos entre los que ya tienen benchmark y los que no
    models_with_bench = []
    models_without_bench = []
    for m in models:
        info = get_model_benchmark_info(m)
        if info["has_benchmark"]:
            models_with_bench.append((m, info))
        else:
            models_without_bench.append((m, info))


    ordered_model_list = [m for m, _ in models_with_bench] + [m for m, _ in models_without_bench]


    selected_models = []
    mode_opt = args.mode


    if args.all:
        selected_models = ordered_model_list
    elif args.pending:
        selected_models = [m for m, _ in models_without_bench]
        if not selected_models:
            print(c_green("✓ ¡Todos los modelos instalados ya cuentan con benchmark!"))
            sys.exit(0)
    elif args.completed:
        selected_models = [m for m, _ in models_with_bench]
        if not selected_models:
            print(c_yellow("⚠️ Aún no hay modelos con benchmark realizado."))
            sys.exit(0)
    elif args.model:
        for m in ordered_model_list:
            if args.model.lower() in m.name.lower():
                selected_models.append(m)
        if not selected_models:
            print(c_red(f"❌ Modelo '{args.model}' no encontrado."))
            sys.exit(1)
    elif args.repush_vals:
        selected_models = [
            m for m in ordered_model_list
            if (VALS_RESULTS_DIR / split_base_stem(m.name) / "stats.json").exists()
        ]
    else:
        print(c_blue("╭──────────────────────────────────────────────────────────────╮"))
        print(c_blue("│") + c_yellow(f" ⚔️  AI-CLI ARENA {ARENA_TRACK.upper()}: TORNEO DE MODELOS & BENCHMARK HARNESS   ") + c_blue("│"))
        print(c_blue("╰──────────────────────────────────────────────────────────────╯"))
        active_srv = _inspect_running_server(port=1234)
        if active_srv is not None:
            srv_model = Path(active_srv["model_path"]).name if active_srv.get("model_path") else (active_srv.get("model_alias") or "desconocido")
            srv_ctx = f", ctx={active_srv['n_ctx']:,}" if active_srv.get("n_ctx") else ""
            print(c_green(f"🟢 Servidor activo en :1234 -> {srv_model}{srv_ctx} (se reutilizará si eliges este modelo)"))


        print(f"\n{c_green(f'🏆 MODELOS CON BENCHMARK ({len(models_with_bench)} completados):')}")
        if models_with_bench:
            for idx, (m, info) in enumerate(models_with_bench, 1):
                sz = get_split_group_size_bytes(m) / (1024**3)
                score_val = info.get("score")
                if info.get("disqualified"):
                    score_str = c_red("🚫 DESCALIFICADO (0/100)")
                else:
                    score_str = f"Score: {c_yellow(str(score_val) + '/100')}" if score_val is not None else "✓ Evaluado"
                speed_str = f" | {info['speed']:.1f} t/s" if info.get("speed") else ""
                
                stars = info.get("stars", 0)
                stars_str = f" | {c_yellow('⭐'*stars + '☆'*(5-stars))}" if stars > 0 else ""
                
                playable = info.get("playable")
                if info.get("disqualified"):
                    status_str = ""
                elif playable is True:
                    status_str = f" | {c_green('✓ Jugable')}"
                elif playable is False:
                    status_str = f" | {c_red('❌ Roto')}"
                else:
                    status_str = ""


                print(f"  {idx:2d}) {c_bold(m.name)} ({sz:.2f} GB) -> [{score_str}{speed_str}{stars_str}{status_str}]")
        else:
            print("  (Ningún modelo evaluado aún)")


        offset = len(models_with_bench)
        print(f"\n{c_yellow(f'⏳ MODELOS SIN BENCHMARK ({len(models_without_bench)} pendientes):')}")
        if models_without_bench:
            for idx, (m, info) in enumerate(models_without_bench, offset + 1):
                sz = get_split_group_size_bytes(m) / (1024**3)
                print(f"  {idx:2d}) {c_bold(m.name)} ({sz:.2f} GB) -> {c_red('⏳ Pendiente')}")
        else:
            print(c_green("  ✓ ¡Todos los modelos ya tienen benchmark!"))


        print(f"\n{c_cyan('✦ Opciones de Torneo:')}")
        if models_without_bench:
            print(f"  {c_yellow(f'P) ⏳ Correr solo modelos PENDIENTES sin benchmark ({len(models_without_bench)} modelos)')}")
        if models_with_bench:
            print(f"  {c_blue(f'R) 🔄 Re-evaluar solo modelos CON benchmark previo ({len(models_with_bench)} modelos)')}")
        print(f"  {c_green(f'A) 🚀 Correr TODOS en modo Torneo Automático ({len(ordered_model_list)} modelos)')}")
        print(f"  0) Salir")


        opt = input(f"\nElige una opción o modelo [P, R, A, 1-{len(ordered_model_list)}, 0]: ").strip()
        if opt == "0" or not opt:
            sys.exit(0)


        if opt.lower() == "p":
            selected_models = [m for m, _ in models_without_bench]
            if not selected_models:
                print(c_green("✓ No hay modelos pendientes por evaluar."))
                sys.exit(0)
        elif opt.lower() == "r":
            selected_models = [m for m, _ in models_with_bench]
            if not selected_models:
                print(c_yellow("⚠️ No hay modelos evaluados previamente."))
                sys.exit(0)
        elif opt.lower() == "a":
            selected_models = ordered_model_list
        elif opt.isdigit() and 1 <= int(opt) <= len(ordered_model_list):
            selected_models = [ordered_model_list[int(opt) - 1]]
        else:
            print(c_red("Opción inválida."))
            sys.exit(1)


        track_desc = "Agente real Pi + Chrome CDP + DOM estricto" if ARENA_TRACK == "v2" else "Legacy v1"
        print(c_yellow(f"\nModos de Harness — ARENA {ARENA_TRACK.upper()} ({track_desc}):"))
        if ARENA_TRACK == "v2":
            print(f"  1) {c_green('🥧 Arena V2 Real Agent Harness (Pi Coding Agent)')} (Edición quirúrgica read/edit/write + verify_snake.py Chrome CDP, budget ∞) [DEFAULT / RECOMENDADO]")
            print(f"  2) {c_cyan('🔄 Loop Engineering TDD')} (Re-generación completa por iteración, budget ∞, fallback sin tools)")
            print(f"  3) {c_yellow('⚡ Single-Shot')} (1 pasada directa evaluada con Chrome CDP + DOM)")
            print(f"  4) {c_blue('📊 Vals Multi-Domain Index')} (24 pruebas: Código Python/SQLite, Mate, Lógica, Redacción, JSON -> Puntaje General)")
        else:
            print(f"  1) {c_green('🔄 Loop Engineering Harness')} (Auto-testing iterativo TDD, 100k budget, auto-compaction) [RECOMENDADO v1]")
            print(f"  2) {c_cyan('🥧 Pi Coding Agent Harness')} (Agente Pi con edit/write/bash + verify_snake.py)")
            print(f"  3) {c_yellow('⚡ Single-Shot')} (1 pasada directa)")
            print(f"  4) {c_blue('📊 Vals Multi-Domain Index')} (24 pruebas multi-área tipo Artificial Analysis)")


        default_m = "4" if args.suite == "vals" else "1"
        mode_opt = input(f"\nElige el modo [1/2/3/4, Enter={default_m}]: ").strip()
        if not mode_opt:
            mode_opt = default_m


    if args.repush_vals:
        if not selected_models:
            print(c_yellow("⚠️ No hay resultados en benchmarks/vals_results/ para re-enviar."))
            sys.exit(0)
        for m in selected_models:
            repush_saved_vals(m, args.push_portal or DEFAULT_PORTAL_URL, portal_key=args.portal_key)
        sys.exit(0)

    if args.suite == "vals" and not mode_opt:
        mode_opt = "vals"
    runner_kind = resolve_arena_mode_runner(mode_opt, track=ARENA_TRACK)
    on_exists_policy = "overwrite" if args.force else args.on_exists
    results = []
    for m in selected_models:
        if runner_kind == "vals":
            res = run_vals_benchmark(
                m,
                push_portal_url=args.push_portal,
                portal_key=args.portal_key,
                stream_tokens=not args.no_stream,
                on_exists=on_exists_policy,
                confirm_timeout=args.confirm_timeout,
            )
        elif runner_kind == "pi":
            res = run_pi_agent_benchmark(m, max_session_tokens=args.max_tokens)
        elif runner_kind == "single":
            res = run_single_shot_benchmark(m)
        else:
            res = run_loop_engineering_benchmark(m, max_session_tokens=args.max_tokens)

        if res and not res.get("kept_existing_server") and not res.get("skipped_existing") and not res.get("cancelled"):
            results.append(res)
        if isinstance(res, dict) and (res.get("interrupted") or res.get("cancelled")):
            break


    if runner_kind == "vals":
        if results:
            print_and_save_vals_leaderboard(results)
    else:
        print_and_save_leaderboard(results)


if __name__ == "__main__":
    main()