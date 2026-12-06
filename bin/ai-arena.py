#!/usr/bin/env python3
# ==============================================================================
# AI-CLI ARENA: LLM TOURNAMENT & LOOP ENGINEERING HARNESS
# ==============================================================================
import os
import sys
import json
import time
import re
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

MODELS_DIR = PROJECT_ROOT / "models"
PRESETS_DIR = PROJECT_ROOT / "presets"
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


def start_server_for_model(model_path):
    kill_server()
    name = model_path.name
    preset = load_preset_for_model(name)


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

    gpu_layers = preset.get("AI_GPU_LAYERS", "auto")
    raw_ctx = int(preset.get("AI_CTX_SIZE", str(MIN_ARENA_CTX_SIZE)))
    ctx_size = str(max(MIN_ARENA_CTX_SIZE, raw_ctx))
    preset["AI_CTX_SIZE"] = ctx_size
    cache_k = preset.get("AI_CACHE_TYPE_K", "q4_0")
    cache_v = preset.get("AI_CACHE_TYPE_V", "q4_0")
    fit_val = preset.get("AI_FIT", "on" if str(gpu_layers).lower() == "auto" else "")
    cache_ram = os.environ.get("AI_CACHE_RAM", "512" if is_intel_igpu else "4096")
    load_mode_val = preset.get("AI_LOAD_MODE", "")
    lazy_mode_val = preset.get("AI_LAZY_MODE", "")
    mtp = preset.get("AI_MTP", "off")
    mtp_draft = preset.get("AI_MTP_DRAFT_MAX", "2")

    if is_intel_igpu:
        # On Intel integrated GPUs, llama.cpp >= 1.1.1-dev reports mmap_support=false and
        # disables mmap/lazy-mode under load_mode=auto; forcing mmap+lazy prevents OOMs.
        if not load_mode_val and "--load-mode" in help_out:
            load_mode_val = "mmap"
        if not lazy_mode_val and "--lazy-mode" in help_out:
            lazy_mode_val = "on"
        # For large models (>6 GiB) on shared-RAM iGPUs, keep layers on CPU+mmap so Vulkan
        # allocations do not exhaust system RAM or throttle token generation.
        model_bytes = get_split_group_size_bytes(model_path)
        if model_bytes > 6 * 1024 ** 3 and not os.environ.get("AI_ARENA_FORCE_GPU_LAYERS"):
            gpu_layers = "0"
            fit_val = ""
            device_arg = []
        elif str(gpu_layers) == "0":
            device_arg = []
    elif str(gpu_layers) == "0":
        device_arg = []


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
    ] + device_arg + [
        "--jinja",
        "--flash-attn", "auto",
        "--parallel", "1",
        "--cache-ram", str(cache_ram),
        "--context-shift",
        "--cache-type-k", cache_k,
        "--cache-type-v", cache_v,
        "--alias", "localmodel",
        "--reasoning", "on",
        "--reasoning-budget", str(STANDARD_THINKING_BUDGET),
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


    spec_type = preset.get("AI_SPEC_TYPE", "")
    model_draft = preset.get("AI_MODEL_DRAFT", "")
    spec_draft_n_max = preset.get("AI_SPEC_DRAFT_N_MAX", "3")


    if not model_draft:
        m_lower = name.lower()
        if "nemotron" in m_lower or "bolt" in m_lower:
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
                ])
            else:
                print(c_yellow(f"⚠️ Draft model '{model_draft}' no encontrado localmente; iniciando sin speculative draft."))
        else:
            cmd.extend(["--spec-type", spec_type, "--spec-draft-n-max", str(spec_draft_n_max)])
    elif mtp.lower() == "on" and ("mtp" in name.lower() or "qwen3.6" in name.lower() or "qwen4" in name.lower()):
        cmd.extend(["--spec-type", "draft-mtp", "--spec-draft-n-max", str(mtp_draft)])


    global _ACTIVE_LOG_HANDLE
    log_file = PROJECT_ROOT / "llama-server.log"
    _ACTIVE_LOG_HANDLE = open(log_file, "w", encoding="utf-8", errors="replace")


    proc = subprocess.Popen(
        cmd,
        stdout=_ACTIVE_LOG_HANDLE,
        stderr=subprocess.STDOUT,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    )


    ok, msg = wait_for_server(proc=proc, port=1234, timeout=75)
    if not ok:
        kill_server()
        return False, msg
    return True, preset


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


    print(c_blue("\n✦ Levantando llama-server con aceleración Vulkan y preset calibrado..."))
    ok, preset_info = start_server_for_model(model_path)
    if not ok:
        print(c_red(f"❌ Error al iniciar servidor: {preset_info}"))
        return None


    ctx_limit = max(MIN_ARENA_CTX_SIZE, int(preset_info.get("AI_CTX_SIZE", str(MIN_ARENA_CTX_SIZE)))) if isinstance(preset_info, dict) else MIN_ARENA_CTX_SIZE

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
        kill_server()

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


def _ensure_harness_python_shims() -> Path:
    """Create cross-shell python/python3 shims so Pi bash/powershell never hits Store stubs."""
    shim_dir = PROJECT_ROOT / "benchmarks" / ".harness_bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    py_exe = str(Path(sys.executable).resolve())
    py_posix = py_exe.replace("\\", "/")
    if len(py_posix) >= 2 and py_posix[1] == ":":
        py_posix = "/" + py_posix[0].lower() + py_posix[2:]
    for name in ("python", "python3"):
        sh_path = shim_dir / name
        sh_path.write_text(f'#!/bin/sh\nexec "{py_posix}" "$@"\n', encoding="utf-8", newline="\n")
        cmd_path = shim_dir / f"{name}.cmd"
        cmd_path.write_text(f'@echo off\r\n"{py_exe}" %*\r\n', encoding="utf-8", newline="")
        try:
            os.chmod(sh_path, 0o755)
        except Exception:
            pass
    return shim_dir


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
        _w(f"\n\033[1;35m🥧 [Auto-Compaction iniciada: {evt.get('reason', 'threshold')}]\033[0m\n")
        return

    if etype == "compaction_end":
        _w("\033[1;32m✓ Contexto compactado cleanly\033[0m\n")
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
        state["last_stop_reason"] = str(msg.get("stopReason", "") or "")
        state["last_had_tool_or_text"] = has_tool_or_text
        state["last_thinking_tail"] = think_tail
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
    print(f"🥧 Compaction: Activa (reserveTokens=16k, keepRecent=20k)")
    budget_str = f"{max_session_tokens:,} tokens" if max_session_tokens and max_session_tokens > 0 else "Ilimitado (∞ — el agente decide cuándo terminar; Ctrl+C para interrumpir)"
    print(f"🎯 Presupuesto de Sesión: {budget_str}")


    print(c_blue("\n✦ Levantando llama-server con aceleración Vulkan y preset calibrado..."))
    ok, preset_info = start_server_for_model(model_path)
    if not ok:
        print(c_red(f"❌ Error al iniciar servidor: {preset_info}"))
        return None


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
        "Ya estás ubicado dentro del directorio de trabajo actual (`./`). NO ejecutes `cd /C:/...`; usa directamente rutas relativas (`snake.html`).\n"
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
    import shutil
    import threading
    harness_bin = _ensure_harness_python_shims()
    env = os.environ.copy()
    env["LLAMA_BASE_URL"] = "http://127.0.0.1:1234"
    env["PI_OFFLINE"] = "1"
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
        "--tools", "read,write,edit,bash,powershell,grep,ls",
        "--no-extensions",
        "--no-mcp",
        "--session", str(pi_session_file),
        "--approve",
    ]

    max_pi_wall_seconds = int(os.environ.get("AI_ARENA_PI_TIMEOUT", "0") or 0)
    max_pi_wakeups = int(os.environ.get("AI_ARENA_PI_MAX_ROUNDS", "6") or 6)
    interrupted_by_user = False
    out_file = model_safe_dir / "snake.html"
    stream_state: dict = {"cum_in": 0, "cum_out": 0}
    round_idx = 1
    current_prompt = pi_prompt
    prev_fingerprint = None
    stagnation_count = 0
    best_score = -1
    best_code = ""
    best_passed: list[str] = []
    best_failed: list[str] = []

    print(c_green("\n✦ Lanzando agente Pi (Arena V2 Real Harness) con streaming token-a-token en vivo...\n"))
    try:
        while round_idx <= max_pi_wakeups:
            if round_idx > 1:
                print(c_yellow(f"\n🔁 [HARNESS WAKEUP RONDA {round_idx}/{max_pi_wakeups}] Reanudando sesión Pi para corregir fallos pendientes..."))

            proc = None
            stderr_thread = None
            round_cmd = pi_base_cmd + pi_common_args + ["-p", current_prompt]
            stream_state["last_had_tool_or_text"] = True
            stream_state["last_thinking_tail"] = ""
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

                hit_limit = False
                if proc.stdout:
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if line:
                            try:
                                evt = json.loads(line)
                                if isinstance(evt, dict):
                                    render_pi_json_event(evt, stream_state)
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

                if proc and proc.poll() is None:
                    try:
                        proc.wait(timeout=10)
                    except Exception:
                        proc.kill()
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

            code_str = out_file.read_text(encoding="utf-8", errors="ignore") if out_file.exists() else ""
            score, _, passed, failed = evaluate_code_deep(code_str)
            if score >= best_score and code_str:
                best_score = score
                best_code = code_str
                best_passed = passed
                best_failed = failed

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

            if stagnation_count >= 2:
                print(c_yellow(f"\n⚠️ Pi no produjo nuevos cambios tras {stagnation_count} reanudaciones (puntuación actual: {score}/100). Finalizando sesión."))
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
        kill_server()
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


def resolve_arena_mode_runner(mode_opt: str | None, track: str = "v2") -> str:
    """Resolve user/CLI mode selection into canonical runner: 'pi', 'loop', or 'single'."""
    raw = (mode_opt or "").strip().lower()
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
    parser.add_argument("--mode", type=str, choices=["1", "2", "3", "pi", "loop", "single"], default=None, help="En v2: 1/pi=Agente Pi real [default], 2/loop=Loop TDD, 3/single=Single-Shot")
    parser.add_argument("--track", type=str, choices=["v2", "v1"], default="v2", help="Track de Arena (v2=Real Agent + Chrome CDP [default], v1=legacy)")
    parser.add_argument("--max-tokens", type=int, default=MAX_TEST_TOKEN_BUDGET, help="Presupuesto máximo de tokens por sesión (0 = ilimitado estilo TUI [default])")
    parser.add_argument("--all", action="store_true", help="Correr todos los modelos instalados")
    parser.add_argument("--pending", "--sin-benchmark", "--untested", action="store_true", help="Correr únicamente modelos que no tienen benchmark")
    parser.add_argument("--completed", "--con-benchmark", action="store_true", help="Correr únicamente modelos que ya tienen benchmark")
    args = parser.parse_args()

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
    else:
        print(c_blue("╭──────────────────────────────────────────────────────────────╮"))
        print(c_blue("│") + c_yellow(f" ⚔️  AI-CLI ARENA {ARENA_TRACK.upper()}: TORNEO DE MODELOS & BENCHMARK HARNESS   ") + c_blue("│"))
        print(c_blue("╰──────────────────────────────────────────────────────────────╯"))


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
        else:
            print(f"  1) {c_green('🔄 Loop Engineering Harness')} (Auto-testing iterativo TDD, 100k budget, auto-compaction) [RECOMENDADO v1]")
            print(f"  2) {c_cyan('🥧 Pi Coding Agent Harness')} (Agente Pi con edit/write/bash + verify_snake.py)")
            print(f"  3) {c_yellow('⚡ Single-Shot')} (1 pasada directa)")


        mode_opt = input("\nElige el modo [1/2/3, Enter=1]: ").strip()
        if not mode_opt:
            mode_opt = "1"


    runner_kind = resolve_arena_mode_runner(mode_opt, track=ARENA_TRACK)
    results = []
    for m in selected_models:
        if runner_kind == "pi":
            res = run_pi_agent_benchmark(m, max_session_tokens=args.max_tokens)
        elif runner_kind == "single":
            res = run_single_shot_benchmark(m)
        else:
            res = run_loop_engineering_benchmark(m, max_session_tokens=args.max_tokens)

        if res:
            results.append(res)
        if isinstance(res, dict) and res.get("interrupted"):
            break


    print_and_save_leaderboard(results)


if __name__ == "__main__":
    main()