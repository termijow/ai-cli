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

MODELS_DIR = PROJECT_ROOT / "models"
PRESETS_DIR = PROJECT_ROOT / "presets"
RESULTS_DIR = PROJECT_ROOT / "benchmarks" / "arena"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)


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
MAX_TEST_TOKEN_BUDGET = 100000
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
    try:
        dev_res = subprocess.run([str(exe), "--list-devices"], capture_output=True, text=True, timeout=5)
        out = (dev_res.stdout or "") + (dev_res.stderr or "")
        if "Vulkan0" in out:
            device_arg = ["--device", "Vulkan0"]
        elif "CUDA0" in out:
            device_arg = ["--device", "CUDA0"]
    except Exception:
        pass
    if not device_arg and sys.platform == "win32":
        device_arg = ["--device", "Vulkan0"]


    gpu_layers = preset.get("AI_GPU_LAYERS", "auto")
    raw_ctx = int(preset.get("AI_CTX_SIZE", str(MIN_ARENA_CTX_SIZE)))
    ctx_size = str(max(MIN_ARENA_CTX_SIZE, raw_ctx))
    preset["AI_CTX_SIZE"] = ctx_size
    cache_k = preset.get("AI_CACHE_TYPE_K", "q4_0")
    cache_v = preset.get("AI_CACHE_TYPE_V", "q4_0")
    fit_val = preset.get("AI_FIT", "on" if str(gpu_layers).lower() == "auto" else "")
    mtp = preset.get("AI_MTP", "off")
    mtp_draft = preset.get("AI_MTP_DRAFT_MAX", "2")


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
        "--cache-ram", "4096",
        "--context-shift",
        "--cache-type-k", cache_k,
        "--cache-type-v", cache_v,
        "--alias", "localmodel",
        "--reasoning", "on",
        "--reasoning-budget", str(STANDARD_THINKING_BUDGET),
        "--reasoning-format", "deepseek",
        "--predict", str(STANDARD_MAX_TOKENS)
    ]
    if fit_val:
        cmd.extend(["--fit", fit_val])
        if fit_val.lower() == "on":
            cmd.extend(["--fit-ctx", str(ctx_size)])

    if preset.get("AI_LOAD_MODE"):
        cmd.extend(["--load-mode", preset["AI_LOAD_MODE"]])
    if preset.get("AI_LAZY_MODE"):
        cmd.extend(["--lazy-mode", preset["AI_LAZY_MODE"]])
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
    """
    Suite profunda de verificación automatizada (Harness de Calidad).
    Valida estructura HTML, sintaxis JavaScript con Node.js, Canvas 2D, Web Audio API,
    controles táctiles, localStorage y ausencia de placeholders.
    """
    score = 0
    passed = []
    failed = []


    # 1. Estructura HTML y Meta viewport (15 pts)
    if "<!DOCTYPE html>" in code_str or "<html" in code_str:
        score += 10
        passed.append("Estructura HTML5 válida (+10)")
    else:
        failed.append("Falta declaración <!DOCTYPE html> o estructura <html> básica.")


    if 'name="viewport"' in code_str or "viewport" in code_str.lower():
        score += 5
        passed.append("Meta viewport para responsividad móvil (+5)")
    else:
        failed.append("Falta meta viewport para adaptación móvil (<meta name='viewport' content='width=device-width, initial-scale=1.0'>).")


    # 2. Sintaxis JavaScript mediante Node.js (15 pts)
    js_code = ""
    script_matches = re.findall(r"<script[^>]*>([\s\S]*?)</script>", code_str, re.IGNORECASE)
    if script_matches:
        js_code = "\n".join(script_matches)


    if js_code.strip():
        temp_js = PROJECT_ROOT / "scratch_syntax_check.js"
        try:
            with open(temp_js, "w", encoding="utf-8") as f:
                f.write(js_code)
            
            node_cmd = ["node", "--check", str(temp_js)]
            res = subprocess.run(node_cmd, capture_output=True, text=True, timeout=5)
            if res.returncode == 0:
                score += 15
                passed.append("JavaScript 100% válido y libre de errores de sintaxis (+15)")
            else:
                err_lines = [l.strip() for l in res.stderr.splitlines() if "SyntaxError" in l or "^" in l]
                err_summary = " | ".join(err_lines[:2]) if err_lines else res.stderr.strip()[:100]
                failed.append(f"Error de sintaxis en JavaScript detectado por Node: {err_summary}")
        except Exception:
            if "function" in js_code and "{" in js_code:
                score += 10
                passed.append("Estructura JavaScript presente (+10)")
        finally:
            if temp_js.exists():
                try: temp_js.unlink()
                except Exception: pass
    else:
        failed.append("No se encontró bloque <script> con código JavaScript ejecutable.")


    # 3. Canvas 2D y Renderizado (15 pts)
    if "<canvas" in code_str and ("getContext('2d')" in code_str or 'getContext("2d")' in code_str):
        score += 15
        passed.append("Canvas 2D con contexto gráfico inicializado (+15)")
    else:
        failed.append("Falta elemento <canvas> o llamada a getContext('2d').")


    # 4. Game Loop fluido y detección de bucle congelado (10 pts)
    has_raf = "requestAnimationFrame" in code_str
    has_interval = "setInterval" in code_str
    if has_raf or has_interval:
        # Detectar patrón de bucle congelado: comparar delta sin acumulador
        has_accumulator = any(k in code_str for k in ["accumulator", "tickAccumulator", "+= delta", "+= dt", "+= (dt", "+= deltaTime", "acc +=", "Math.floor(delta /"])
        checks_dt = any(k in code_str for k in ["dt >", "dt <", "dt >=", "dt <=", "delta >", "delta <", "delta >=", "delta <=", "deltaTime >", "deltaTime <", "deltaTime >=", "deltaTime <="])
        if has_raf and not has_interval and checks_dt and not has_accumulator:
            score += 3
            passed.append("Estructura de Game Loop con requestAnimationFrame (+3)")
            failed.append("BUG CRÍTICO DE BUCLE CONGELADO: Estás comparando delta time sin acumularlo entre frames (ej: 'lastTime = timestamp' en cada frame). En 60Hz delta es ~16ms, por lo que nunca alcanza el umbral de tick y la serpiente queda inmóvil. Solución: usa un acumulador de tiempo (accumulator += deltaTime; if (accumulator >= tickMs) { update(); accumulator = 0; }).")
        else:
            score += 10
            passed.append("Bucle de juego (Game Loop) continuo y funcional (+10)")
    else:
        failed.append("Falta bucle de juego continuo (requestAnimationFrame o setInterval).")


    # 5. Web Audio API sintetizada y desbloqueada (15 pts)
    has_audio_ctx = "AudioContext" in code_str or "webkitAudioContext" in code_str
    has_oscillator = "createOscillator" in code_str or "OscillatorNode" in code_str
    has_resume = ".resume()" in code_str
    if has_audio_ctx and has_oscillator and has_resume:
        score += 15
        passed.append("Web Audio API completa con sintetizador procedimental y .resume() en interacción (+15)")
    elif has_audio_ctx and has_oscillator:
        score += 10
        passed.append("AudioContext y osciladores presentes (+10)")
        failed.append("Audio bloqueado por política de autoplay: llama a audioCtx.resume() dentro del listener de click o inicio del juego para que suene en navegadores modernos.")
    elif has_audio_ctx:
        score += 6
        passed.append("AudioContext inicializado pero faltan osciladores (+6)")
        failed.append("Web Audio API incompleta: usa createOscillator() y createGain() para sintetizar sonidos al comer y morir.")
    else:
        failed.append("Falta Web Audio API: el juego debe sintetizar sonidos procedimentales sin archivos externos.")


    # 6. Controles: Teclado + Touch D-Pad + Protección de giro (15 pts)
    has_kbd = "keydown" in code_str or "ArrowUp" in code_str or "keyCode" in code_str or "key" in code_str
    has_touch = "touchstart" in code_str or "pointerdown" in code_str or "dpad" in code_str.lower() or "touch" in code_str.lower()
    has_flawed_math = "snake[0].x * newDir.x" in code_str or "head.x * newDir.x" in code_str
    if has_kbd and has_touch and not has_flawed_math:
        score += 15
        passed.append("Controles duales completos: Teclado (WASD/Flechas) + D-Pad táctil móvil (+15)")
    elif has_kbd and has_touch and has_flawed_math:
        score += 10
        passed.append("Controles duales presentes pero con bug de giro (+10)")
        failed.append("Bug matemático en giro: Estás multiplicando la posición del cuerpo por la dirección ('head.x * newDir.x'), lo que bloquea el giro cuando x=0. Compara directamente vectores (ej: if (dx !== 0 && currentDx === -dx) return).")
    elif has_kbd:
        score += 8
        passed.append("Controles de teclado implementados (+8)")
        failed.append("Faltan controles táctiles: añade botones D-Pad en pantalla con eventos touchstart/touchend para móvil.")
    else:
        failed.append("Faltan controles de teclado y controles táctiles.")


    # 7. LocalStorage High Score (10 pts)
    if "localStorage" in code_str and ("setItem" in code_str or "getItem" in code_str):
        score += 10
        passed.append("Récord persistente (High Score) en localStorage (+10)")
    else:
        failed.append("Falta persistencia de récord: usa localStorage.getItem() y localStorage.setItem().")


    # 8. Efectos visuales y ausencia de placeholders (5 pts)
    if ("particle" in code_str.lower() or "particula" in code_str.lower() or "shake" in code_str.lower()):
        score += 5
        passed.append("Efectos visuales especiales (partículas / screen shake) (+5)")
    else:
        failed.append("Faltan efectos visuales: añade sistema de partículas al comer manzana o screen shake al morir.")


    # 9. Verificación de interactividad de UI (Clicks desbloqueados)
    if "pointer-events: none" in code_str:
        if ("#overlay" in code_str or ".overlay" in code_str) and "pointer-events: auto" not in code_str:
            score -= 10
            failed.append("BUG DE UI BLOQUEADA: Tu overlay tiene 'pointer-events: none' y los botones no tienen 'pointer-events: auto', impidiendo que el usuario pueda hacer click en 'Iniciar Juego'.")


    # 10. Verificación de ejecución runtime en Node con Mock DOM
    if js_code:
        mock_dom = """
        global.window = global;
        global.addEventListener = () => {};
        global.removeEventListener = () => {};
        global.innerHeight = 800;
        global.innerWidth = 1200;
        const mockElem = { addEventListener: ()=>{}, style: {}, classList: { add: ()=>{}, remove: ()=>{} }, textContent: '', innerText: '', getContext: () => ({ fillRect(){}, strokeRect(){}, clearRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, arc(){}, fill(){}, stroke(){}, save(){}, restore(){}, translate(){}, scale(){}, createLinearGradient: ()=>({ addColorStop(){} }) }) };
        global.document = {
            getElementById: () => mockElem,
            querySelector: () => mockElem,
            querySelectorAll: () => [mockElem],
            addEventListener: () => {}
        };
        global.localStorage = { getItem: () => '0', setItem: () => {} };
        global.AudioContext = class { constructor(){ this.currentTime=0; this.destination={}; this.state='running'; } createOscillator() { return { connect(){}, start(){}, stop(){}, frequency:{setValueAtTime(){}} }; } createGain() { return { connect(){}, gain:{setValueAtTime(){}, exponentialRampToValueAtTime(){}} }; } };
        global.webkitAudioContext = global.AudioContext;
        global.performance = { now: () => Date.now() };
        global.requestAnimationFrame = () => 1;
        """
        try:
            runtime_res = subprocess.run(["node", "-e", mock_dom + "\n" + js_code], capture_output=True, text=True, timeout=5)
            if runtime_res.returncode != 0 and ("ReferenceError" in runtime_res.stderr or "TypeError" in runtime_res.stderr):
                err_line = [l.strip() for l in runtime_res.stderr.splitlines() if "Error:" in l]
                err_msg = err_line[0] if err_line else "Error en ejecución de JavaScript"
                score -= 15
                failed.append(f"BUG RUNTIME JAVASCRIPT: {err_msg}. Asegúrate de que todas las variables y elementos del DOM estén definidos en el ámbito (scope) correcto.")
        except Exception:
            pass


    score = max(0, min(score, 100))
    details = passed + [f"PENDIENTE: {f}" for f in failed]
    return score, details, passed, failed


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
        "1. Revisa detenidamente el código que entregaste en la iteración previa.",
        "2. Utiliza tu presupuesto de razonamiento (thinking budget) para diagnosticar la causa exacta de cada uno de los fallos listados arriba.",
        "3. Soluciona cada fallo asegurando que:",
        "   - Si hubo errores de sintaxis en JavaScript, queden 100% corregidos.",
        "   - Si faltaban controles táctiles, implementa el D-Pad virtual en pantalla con eventos touchstart/touchend.",
        "   - Si faltaba Web Audio API, inicializa AudioContext con osciladores y gain nodes para comer manzana y morir.",
        "   - La estética retro cyberpunk y el canvas 2D se mantengan limpios y fluidos.",
        "4. Entrega el archivo HTML autocontenido completo y corregido dentro de un bloque ```html ... ```. Cero placeholders, cero código cortado.",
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


def run_loop_engineering_benchmark(model_path, max_session_tokens=MAX_TEST_TOKEN_BUDGET, max_iterations=4):
    """
    Harness de Loop Engineering / TDD iterativo:
    Ejecuta el modelo, testea el resultado con Node.js y verificadores profundos,
    le entrega feedback de fallos al modelo y permite que itere hasta alcanzar 100/100
    o agotar el presupuesto de 100k tokens con auto-compaction.
    """
    model_name = model_path.name
    print(c_cyan(f"\n========================================================"))
    print(c_yellow(f"🚀 INICIANDO HARNESS LOOP ENGINEERING: {model_name}"))
    print(c_cyan(f"========================================================"))
    print(f"📦 Tamaño: {get_split_group_size_bytes(model_path) / (1024**3):.2f} GB")
    print(f"🧠 Thinking Budget: {STANDARD_THINKING_BUDGET} tokens / iteración")
    print(f"📤 Ventana Max Output: {STANDARD_MAX_TOKENS} tokens / iteración")
    print(f"🎯 Presupuesto Total de Sesión: {max_session_tokens:,} tokens")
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
        while iteration <= max_iterations and total_session_tokens < max_session_tokens:
            print(c_cyan(f"\n──────────────────────────────────────────────────────────"))
            print(c_yellow(f"🔄 ITERACIÓN {iteration} / {max_iterations}"))
            print(f"📊 Presupuesto usado: {c_bold(f'{total_session_tokens:,}')} / {max_session_tokens:,} tokens (Restante: {max_session_tokens - total_session_tokens:,})")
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
            total_time += res.elapsed_s
            if res.tok_sec > 0:
                speeds.append(res.tok_sec)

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

            if total_session_tokens >= max_session_tokens:
                print(c_yellow(f"\n⚠️ Presupuesto total de {max_session_tokens:,} tokens alcanzado. Finalizando ciclo TDD."))
                break

            if iteration < max_iterations:
                feedback = build_iteration_feedback(iteration, score, failed, html_code)
                # Conservar solo código limpio/acotado en el historial para evitar bloat de contexto
                clean_hist_code = html_code if len(html_code) <= 12000 else html_code[:12000] + "\n<!-- ...truncado por longitud... -->"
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
        "size_gb": round(get_split_group_size_bytes(model_path) / (1024**3), 2),
        "tokens": total_session_tokens,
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


def run_pi_agent_benchmark(model_path):
    """Ejecuta el harness del agente Pi (@earendil-works/pi-coding-agent) en modo no-interactivo."""
    model_name = model_path.name
    print(c_cyan(f"\n========================================================"))
    print(c_yellow(f"🚀 INICIANDO PI CODING AGENT HARNESS: {model_name}"))
    print(c_cyan(f"========================================================"))
    print(f"📦 Tamaño: {get_split_group_size_bytes(model_path) / (1024**3):.2f} GB")
    print(f"🧠 Pi Thinking Budget: High (8,192 tokens)")
    print(f"🥧 Compaction: Activa (reserveTokens=16k, keepRecent=20k)")
    print(f"🎯 Presupuesto de Sesión: {MAX_TEST_TOKEN_BUDGET:,} tokens")


    print(c_blue("\n✦ Levantando llama-server con aceleración Vulkan y preset calibrado..."))
    ok, preset_info = start_server_for_model(model_path)
    if not ok:
        print(c_red(f"❌ Error al iniciar servidor: {preset_info}"))
        return None


    model_safe_dir = RESULTS_DIR / split_base_stem(model_name)
    model_safe_dir.mkdir(parents=True, exist_ok=True)


    pi_prompt = (
        "Eres un ingeniero senior de videojuegos web. Tu misión es crear snake.html en este directorio actual.\n"
        "Requisitos: juego arcade retro Snake completo en Canvas 2D, Web Audio API sintetizada, localStorage high score, teclado y controles táctiles D-Pad.\n"
        "Crea el archivo snake.html, inspecciónalo y asegúrate de que no tenga errores de sintaxis y esté 100% completo y funcional."
    )


    t0 = time.time()
    env = os.environ.copy()
    env["LLAMA_BASE_URL"] = "http://127.0.0.1:1234"
    env["PATH"] = r"C:\Program Files\nodejs;C:\Users\USUARIO\AppData\Roaming\npm;" + env.get("PATH", "")


    pi_cmd = ["pi", "-p", pi_prompt, "--thinking", "high", "--approve"]


    print(c_green("\n✦ Lanzando agente Pi en la terminal...\n"))
    try:
        subprocess.run(pi_cmd, cwd=str(model_safe_dir), env=env, shell=(sys.platform == "win32"))
    except Exception as e:
        print(c_red(f"Error ejecutando Pi: {e}"))
    finally:
        kill_server()


    t_total = time.time() - t0


    out_file = model_safe_dir / "snake.html"
    code_str = ""
    if out_file.exists():
        with open(out_file, "r", encoding="utf-8", errors="ignore") as f:
            code_str = f.read()


    score, details, passed, failed = evaluate_code_deep(code_str)


    print(f"\n🏆 Puntuación Final alcanzada por Pi: {c_yellow(f'{score}/100')}")
    for p in passed:
        print(c_green(f"   ✓ {p}"))
    for f in failed:
        print(c_red(f"   ❌ {f}"))


    return {
        "model": model_name,
        "size_gb": model_path.stat().st_size / (1024**3),
        "tokens": 0,
        "time_s": t_total,
        "speed": 0.0,
        "score": score,
        "iterations": 1,
        "out_file": str(out_file)
    }


def run_single_shot_benchmark(model_path):
    """Ejecuta una única pasada rápida sin iteraciones."""
    return run_loop_engineering_benchmark(model_path, max_session_tokens=STANDARD_MAX_TOKENS, max_iterations=1)


def print_and_save_leaderboard(results):
    if not results: return
    results.sort(key=lambda x: (not x.get("disqualified", False), x["score"], x.get("speed", 0)), reverse=True)


    header = f"\n{c_blue('╔════════════════════════════════════════════════════════════════════════════════════════════════╗')}\n"
    header += f"{c_blue('║')} {c_yellow('🏆 LEADERBOARD ARENA DE MODELOS LOCALES (LOOP ENGINEERING & HARNESS)')}                 {c_blue('║')}\n"
    header += f"{c_blue('╠════════════════════════════════════════════════════════════════════════════════════════════════╣')}\n"
    print(header, end="")


    print(f"{'Pos':<4} | {'Modelo':<30} | {'Calidad':<14} | {'Iter':<5} | {'Tokens':<9} | {'Velocidad':<11} | {'Tiempo':<8}")
    print("-" * 102)


    md_lines = [
        "# 🏆 Leaderboard Arena de Modelos Locales (Loop Engineering Harness)",
        "",
        "| Pos | Modelo | Estado / Puntuación | Iteraciones | Tokens Sesión | Velocidad Media | Tiempo Total | Archivo Generado |",
        "|:---:|:---|:---:|:---:|:---:|:---:|:---:|:---|"
    ]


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


        print(f"{idx:<4} | {m_short:<30} | {score_colored} | {iters_str:<5} | {tokens_str:<9} | {c_green(f'{speed_str:<11}')} | {time_str:<8}")


        rel_path = f"benchmarks/arena/{Path(r['out_file']).parent.name}/snake.html"
        md_score = f"🚫 **DESCALIFICADO (0/100)** — {r.get('disqualified_reason', 'Bucle repetitivo')}" if is_disq else f"**{r['score']}/100**"
        md_lines.append(f"| {idx} | **{r['model']}** | {md_score} | {iters_str} | {tokens_str} | {speed_str} | {time_str} | [{Path(r['out_file']).name}]({rel_path}) |")


    print(c_blue("╚════════════════════════════════════════════════════════════════════════════════════════════════╝\n"))


    md_file = RESULTS_DIR / "LEADERBOARD.md"
    with open(md_file, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines) + "\n")
    print(c_green(f"📊 Tabla guardada en Markdown: {md_file}"))


def main():
    import argparse
    parser = argparse.ArgumentParser(description="AI Arena: Torneo de Modelos Locales")
    parser.add_argument("--model", type=str, default=None, help="Nombre o substring del modelo a evaluar")
    parser.add_argument("--mode", type=str, choices=["1", "2", "3"], default=None, help="1=Loop Engineering, 2=Pi Agent, 3=Single-Shot")
    parser.add_argument("--all", action="store_true", help="Correr todos los modelos instalados")
    parser.add_argument("--pending", "--sin-benchmark", "--untested", action="store_true", help="Correr únicamente modelos que no tienen benchmark")
    parser.add_argument("--completed", "--con-benchmark", action="store_true", help="Correr únicamente modelos que ya tienen benchmark")
    args = parser.parse_args()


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
    mode_opt = args.mode or "1"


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
        print(c_blue("│") + c_yellow(" ⚔️  AI-CLI ARENA: TORNEO DE MODELOS & BENCHMARK HARNESS      ") + c_blue("│"))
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


        print(c_yellow("\nModos de Harness de Evaluación:"))
        print(f"  1) {c_green('🔄 Loop Engineering Harness')} (Auto-testing iterativo TDD, 100k budget, auto-compaction) [RECOMENDADO]")
        print(f"  2) {c_cyan('🥧 Pi Coding Agent Harness')} (Agente Pi con herramientas completas de archivo y shell)")
        print(f"  3) {c_yellow('⚡ Single-Shot')} (1 pasada directa)")


        mode_opt = input("\nElige el modo [1/2/3, Enter=1]: ").strip()
        if not mode_opt: mode_opt = "1"


    results = []
    for m in selected_models:
        if mode_opt == "2":
            res = run_pi_agent_benchmark(m)
        elif mode_opt == "3":
            res = run_single_shot_benchmark(m)
        else:
            res = run_loop_engineering_benchmark(m)


        if res:
            results.append(res)


    print_and_save_leaderboard(results)


if __name__ == "__main__":
    main()