#!/bin/bash
set -e

# ==============================================================================
# AI-CLI CORE - V15.0 (Engineering Fixes)
# ==============================================================================

# Cargar configuración del .env de forma portable
_CORE_SOURCE="${BASH_SOURCE[0]:-$0}"
_CLEAN_CORE="${_CORE_SOURCE//\\//}"
_CORE_DIR="${_CLEAN_CORE%/*}"
[[ "$_CORE_DIR" == "$_CLEAN_CORE" ]] && _CORE_DIR="."
SCRIPT_DIR="$(cd -P "$_CORE_DIR" >/dev/null 2>&1 && pwd -P)"
PROJECT_ROOT="$(cd -P "$SCRIPT_DIR/.." >/dev/null 2>&1 && pwd -P)"
if [[ -z "$PROJECT_ROOT" || "$PROJECT_ROOT" == "//" || "$PROJECT_ROOT" == "/" ]] && [[ -n "$AI_CLI_ROOT" ]]; then
    PROJECT_ROOT="$AI_CLI_ROOT"
fi

# Asegurar que curl use el ejecutable del sistema en Windows si el de PortableGit está restringido
if [[ -f "/c/WINDOWS/system32/curl.exe" ]]; then
    curl() { "/c/WINDOWS/system32/curl.exe" "$@"; }
elif [[ -f "/c/Windows/System32/curl.exe" ]]; then
    curl() { "/c/Windows/System32/curl.exe" "$@"; }
fi

if [[ -n "$LOCALAPPDATA" ]]; then
    _WIN_LOCALAPP=$(cygpath -u "$LOCALAPPDATA" 2>/dev/null)
    if [[ -d "$_WIN_LOCALAPP/Programs/Python/Python312" ]]; then
        export PATH="$_WIN_LOCALAPP/Programs/Python/Python312:$_WIN_LOCALAPP/Programs/Python/Python312/Scripts:$PATH"
    fi
elif [[ -d "/c/Users/USUARIO/AppData/Local/Programs/Python/Python312" ]]; then
    export PATH="/c/Users/USUARIO/AppData/Local/Programs/Python/Python312:/c/Users/USUARIO/AppData/Local/Programs/Python/Python312/Scripts:$PATH"
fi

# Localizar intérprete real de Python (evitando stubs de WindowsApps)
get_python_cmd() {
    if [[ -n "$AI_PYTHON_CMD" && -x "$AI_PYTHON_CMD" ]]; then
        echo "$AI_PYTHON_CMD" && return 0
    fi
    if [[ -f "$PROJECT_ROOT/venv/Scripts/python.exe" ]]; then
        echo "$PROJECT_ROOT/venv/Scripts/python.exe" && return 0
    elif [[ -f "$PROJECT_ROOT/venv/bin/python" ]]; then
        echo "$PROJECT_ROOT/venv/bin/python" && return 0
    fi
    if [[ -n "$LOCALAPPDATA" ]]; then
        local win_py="$(cygpath -u "$LOCALAPPDATA" 2>/dev/null)/Programs/Python/Python312/python.exe"
        if [[ -f "$win_py" ]]; then
            echo "$win_py" && return 0
        fi
    fi
    if [[ -f "/c/Users/USUARIO/AppData/Local/Programs/Python/Python312/python.exe" ]]; then
        echo "/c/Users/USUARIO/AppData/Local/Programs/Python/Python312/python.exe" && return 0
    fi
    if command -v py &>/dev/null; then
        echo "py -3" && return 0
    fi
    if command -v python &>/dev/null && python -c "import sys" 2>/dev/null; then
        echo "python" && return 0
    fi
    echo "python3"
}
PYTHON_CMD=$(get_python_cmd)

# Polyfill transparente para jq si no está disponible o está bloqueado por AppLocker
if ! command -v jq &>/dev/null || ! jq --version &>/dev/null 2>&1; then
    jq() {
        "$PYTHON_CMD" "$PROJECT_ROOT/bin/pyjq.py" "$@"
    }
fi

# Wrapper de cálculo flotante robusto (sin dependencia estricta de awk)
calc_float() {
    local expr="$1"
    local fmt="${2:-%.4f}"
    if command -v awk &>/dev/null && awk 'BEGIN{}' 2>/dev/null; then
        awk "BEGIN {printf \"$fmt\", $expr}"
    else
        "$PYTHON_CMD" -c "import sys; print(f'{$expr:$fmt[1:]}')" 2>/dev/null || echo "0.00"
    fi
}

# Wrapper de base de datos SQLite transparente
run_sqlite() {
    local db_path="$1"
    local sql_query="$2"
    if command -v sqlite3 &>/dev/null; then
        sqlite3 "$@"
    else
        "$PYTHON_CMD" -c "
import sqlite3, sys
db, query = sys.argv[1], sys.argv[2]
try:
    conn = sqlite3.connect(db)
    cur = conn.cursor()
    for row in cur.execute(query):
        print('|'.join(str(x) for x in row))
    conn.commit()
    conn.close()
except Exception:
    sys.exit(0)
" "$db_path" "$sql_query"
    fi
}

# Wrapper de control de procesos multiplataforma
kill_process_by_name() {
    local proc="$1"
    if command -v pkill &>/dev/null; then
        pkill -f "$proc" 2>/dev/null || true
    fi
    if command -v taskkill &>/dev/null; then
        taskkill //F //IM "${proc}.exe" 2>/dev/null || \
        taskkill //F //IM "$proc" 2>/dev/null || true
    fi
}

is_server_online() {
    local port="${1:-$PORT}"
    curl -sf -m 2 "http://127.0.0.1:$port/health" >/dev/null 2>&1
}

if [[ -f "$PROJECT_ROOT/.env" ]]; then
    ENV_FILE="$PROJECT_ROOT/.env"
elif [[ -n "$AI_CLI_ROOT" && -f "$AI_CLI_ROOT/.env" ]]; then
    ENV_FILE="$AI_CLI_ROOT/.env"
else
    # Si no se encuentra el .env, no fallamos aquí porque core.sh 
    # suele ser llamado por bin/ai que ya lo cargó, pero notificamos si falta.
    ENV_FILE=""
fi

[[ -n "$ENV_FILE" ]] && source "$ENV_FILE"

# Colores y UI Estilo Gemini
RED='\033[0;31m' ; GREEN='\033[0;32m' ; YELLOW='\033[1;33m' ; BLUE='\033[0;34m' ; NC='\033[0m'

# Configuración base
PORT="${PORT:-8081}"
API_URL="${AI_API_URL:-http://127.0.0.1:$PORT/v1/chat/completions}"
BACKUP_DIR="${AI_BACKUP_DIR:-.ai_backups}"

# 1. UI Gemini
draw_read_box() {
    local file="$1"
    echo -e "${BLUE}╭───────────────────────────────────────────╮${NC}"
    printf "${BLUE}│${NC} %-41s ${BLUE}│${NC}\n" "✓ Read Context: $file"
    echo -e "${BLUE}╰───────────────────────────────────────────╯${NC}"
}

log_info() { echo -e "✦ $1" >&2; }
log_success() { echo -e "${GREEN}✦ $1${NC}" >&2; }
log_warn() { echo -e "${YELLOW}✦ $1${NC}" >&2; }
log_error() { echo -e "${RED}✦ ERROR: $1${NC}" >&2; }

# 2. Gestión de Contexto Automático
get_auto_context() {
    local context=""
    local key_files=("package.json" "globals.css" "app/globals.css" "schema.prisma" "prisma/schema.prisma" "tailwind.config.ts" "tailwind.config.js")
    for f in "${key_files[@]}"; do
        if [[ -f "$f" ]]; then
            draw_read_box "$f"
            context+=$'\n--- FILE: '"$f"' ---\n'
            context+="$(cat "$f")"$'\n'
        fi
    done
    echo "$context"
}

# 3. Filtro de Output
clean_markdown() {
    echo "$1" | sed '/<think>/,/<\/think>/d' | sed '/^```/d' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//'
}

# 4. Motor del LLM (Robustez Crítica)
call_llm_robust() {
    local sys="$1"
    local usr="$2"
    local temp="${AI_TEMPERATURE:-0.2}"

    log_info "Analizando con IA (Temp: $temp)..."

    local payload
    payload=$(jq -n \
        --arg sys "$sys" \
        --arg user "$usr" \
        --argjson t "$temp" \
        --argjson max "${AI_MAX_TOKENS:-8192}" \
        '{"messages": [{"role": "system", "content": $sys}, {"role": "user", "content": $user}], "temperature": $t, "max_tokens": $max}')

    local tmp_res=$(mktemp)
    local http_code
    
    http_code=$(curl -s -o "$tmp_res" -w "%{http_code}" \
        -X POST "$API_URL" \
        -H "Content-Type: application/json" \
        -d "$payload")
    
    if [[ "$http_code" != "200" ]]; then
        log_error "El servidor falló (Status: $http_code)."
        cat "$tmp_res" >&2
        rm -f "$tmp_res"
        exit 1
    fi

    local content
    content=$(jq -r '.choices[0].message.content // empty' "$tmp_res" 2>/dev/null)

    # Sistema de registro de ahorro económico
    # Pricing de referencia: Claude Fable 5 (Input: $10/1M tokens [$0.0000100], Output: $50/1M tokens [$0.0000500])
    local prompt_tokens=$(jq -r '.usage.prompt_tokens // 0' "$tmp_res" 2>/dev/null | tr -d '\r\n')
    local completion_tokens=$(jq -r '.usage.completion_tokens // 0' "$tmp_res" 2>/dev/null | tr -d '\r\n')
    prompt_tokens="${prompt_tokens:-0}"
    completion_tokens="${completion_tokens:-0}"

    local prompt_cost=$(calc_float "$prompt_tokens * 0.0000100" "%.4f")
    local output_cost=$(calc_float "$completion_tokens * 0.0000500" "%.4f")
    local total_saving=$(calc_float "($prompt_tokens * 0.0000100) + ($completion_tokens * 0.0000500)" "%.4f")
    local query_type="${query_type:-code}"
    local active_model="${MODEL_FILE:-local}"
    local new_savings=""

    local py_bin="${PYTHON_CMD:-}"
    if [[ -z "$py_bin" ]]; then
        if [[ -x "$PROJECT_ROOT/venv/Scripts/python.exe" ]]; then
            py_bin="$PROJECT_ROOT/venv/Scripts/python.exe"
        elif [[ -x "$PROJECT_ROOT/venv/bin/python" ]]; then
            py_bin="$PROJECT_ROOT/venv/bin/python"
        elif command -v python3 >/dev/null 2>&1; then
            py_bin="python3"
        elif command -v python >/dev/null 2>&1; then
            py_bin="python"
        fi
    fi

    if [[ -n "$py_bin" && -f "$PROJECT_ROOT/lib/savings_tracker.py" ]]; then
        local tracker_lib="$PROJECT_ROOT/lib"
        if [[ "$py_bin" == *.exe ]] && command -v cygpath >/dev/null 2>&1; then
            tracker_lib="$(cygpath -w "$tracker_lib")"
        fi
        new_savings=$(AI_LIB_DIR="$tracker_lib" "$py_bin" -c '
import os, sys
sys.path.insert(0, os.environ["AI_LIB_DIR"])
from savings_tracker import record_usage
res = record_usage(int(sys.argv[1]), int(sys.argv[2]), query_type=sys.argv[3], model=sys.argv[4])
print(f"{res.get(\"total_savings\", 0.0):.2f}")
' "$prompt_tokens" "$completion_tokens" "$query_type" "$active_model" 2>/dev/null | tr -d '\r\n')
    fi

    if [[ -z "$new_savings" ]]; then
        local savings_file="$HOME/.ai_cli_savings"
        if [[ ! -f "$savings_file" ]]; then
            echo "0.00" > "$savings_file"
        fi
        local current_savings=$(tr -d '\r\n' < "$savings_file" 2>/dev/null)
        current_savings="${current_savings:-0.00}"
        local exact_savings=$(calc_float "$current_savings + $total_saving" "%.4f")
        new_savings=$(calc_float "$exact_savings" "%.2f")
        echo "$new_savings" > "$savings_file"

        # --- Actualización a la base de datos SQLite ---
        local db_file="$HOME/.ai_cli_db.db"
        if [[ -n "$db_file" && -f "$db_file" ]]; then
            run_sqlite "$db_file" "INSERT INTO usage_logs (input_tokens, output_tokens, input_cost, output_savings, total_savings) 
                VALUES ($prompt_tokens, $completion_tokens, $prompt_cost, $output_cost, $exact_savings);" 2>/dev/null || true
        fi

        # --- Historial de consultas ---
        local history_dir="$HOME/.ai_cli_history"
        local history_file="$history_dir/queries.jsonl"
        local timestamp=$(date '+%Y-%m-%d %H:%M:%S')
        mkdir -p "$history_dir"

        local json_entry
        json_entry=$(jq -nc \
            --arg ts "$timestamp" \
            --arg qt "$query_type" \
            --argjson pt "$prompt_tokens" \
            --argjson ct "$completion_tokens" \
            --argjson sv "$total_saving" \
            --argjson tsv "$new_savings" \
            '{"timestamp":$ts, "query_type":$qt, "prompt_tokens":$pt, "completion_tokens":$ct, "savings":$sv, "total_savings":$tsv}' 2>/dev/null)

        if [[ -z "$json_entry" ]]; then
            json_entry="{\"timestamp\":\"$timestamp\",\"query_type\":\"$query_type\",\"prompt_tokens\":$prompt_tokens,\"completion_tokens\":$completion_tokens,\"savings\":$total_saving,\"total_savings\":$new_savings}"
        fi
        echo "$json_entry" >> "$history_file"

        local MAX_HISTORY=200
        if [[ -f "$history_file" ]]; then
            tail -n "$MAX_HISTORY" "$history_file" > "${history_file}.tmp" 2>/dev/null && mv "${history_file}.tmp" "$history_file"
        fi
    fi

    echo -e "\033[0;32m💸 Ahorro vs Claude Fable 5 en esta consulta: \$${total_saving} USD | Total acumulado: \$${new_savings} USD\033[0m" >&2

    rm -f "$tmp_res"

    # Robustez: Protección Crítica contra 'null'
    if [[ -z "$content" || "$content" == "null" ]]; then
        echo -e "${RED}❌ Error: La respuesta de la IA fue nula.${NC}"
        exit 1
    fi

    clean_markdown "$content"
}

# 5. Utilidades de Archivos (Fix Grep)
detect_paths() {
    # Regex exacto para evitar error de 'stray \'
    echo "$1" | grep -oE '[a-zA-Z0-9._/-]+\.[a-zA-Z0-9]+' | sort -u
}

get_base_sys_prompt() {
    if [[ -n "$AI_SYSTEM_PROMPT" ]]; then
        echo -e "$AI_SYSTEM_PROMPT"
        return
    fi
    cat <<'EOF'
Eres un ingeniero de software senior y especialista en arquitectura limpia.

### Principios de trabajo:
1. Precisión sobre verborrea: Proporciona soluciones directas, robustas y funcionales.
2. Pensamiento estructurado: Antes de emitir código complejo, planifica mentalmente los estados, dependencias y casos borde (edge cases).
3. Autocontención: Asegúrate de que el código esté 100% completo, sin placeholders como "// el resto aquí" o funciones inventadas no declaradas.
4. Robustez: Valida tipos, límites de colecciones y variables no inicializadas.

### Formato de salida:
- Si se solicita código: Entrega el bloque de código completo y una breve explicación técnica con viñetas destacando las decisiones clave o advertencias.
- No añadas saludos, disculpas ni relleno conversacional.
EOF
}

apply_changes() {
    local path="$1"
    local raw_content="$2"
    local content=$(clean_markdown "$raw_content")
    
    if [[ ${#content} -lt 1 ]]; then
        log_error "Contenido vacío. No se aplicarán cambios a $path."
        exit 1
    fi

    local tmp=$(mktemp)
    echo "$content" > "$tmp"

    if [[ -f "$path" ]]; then
        echo -e "✦ Cambios propuestos para ${BLUE}$path${NC}:"
        if ! diff --color=always -u "$path" "$tmp"; then
            read -p "✦ ¿Deseas aplicar estos cambios? (y/n): " confirm
            confirm="${confirm%$'\r'}"
            if [[ "$confirm" =~ ^[yYsS] ]]; then
                mkdir -p "$BACKUP_DIR"
                cp "$path" "$BACKUP_DIR/$(basename "$path").$(date +%s).bak"
                mv "$tmp" "$path"
                log_success "¡Logrado! El archivo $path ha sido actualizado."
            else
                log_warn "Cambios descartados para $path."
                rm -f "$tmp"
            fi
        else
            log_info "No se detectaron diferencias para $path."
            rm -f "$tmp"
        fi
    else
        echo -e "✦ Detectado nuevo archivo: ${BLUE}$path${NC}"
        read -p "✦ ¿Confirmas la creación del archivo? (y/n): " confirm
        confirm="${confirm%$'\r'}"
        if [[ "$confirm" =~ ^[yYsS] ]]; then
            mkdir -p "$(dirname "$path")"
            mv "$tmp" "$path"
            log_success "¡Logrado! Archivo $path creado con éxito."
        else
            log_warn "Creación de $path cancelada."
            rm -f "$tmp"
        fi
    fi
}

check_dependencies() {
    for cmd in curl jq git diff; do
        command -v $cmd &> /dev/null || { log_error "Falta dependencia: $cmd"; exit 1; }
    done
}

# 6. Nueva Funcionalidad 'Auto-QA'
ensure_playwright_config() {
    if [[ ! -f "playwright.config.ts" && ! -f "playwright.config.js" ]]; then
        log_info "No se detectó configuración de Playwright. Creando playwright.config.ts por defecto..."
        cat <<EOF > playwright.config.ts
import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './app/test',
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 1 : undefined,
  reporter: 'html',
  use: {
    trace: 'on-first-retry',
  },
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'] },
    },
  ],
});
EOF
        log_success "playwright.config.ts creado."
    fi
}

run_test_loop() {
    local file_path="$1"
    local max_attempts=3
    local attempt=1
    local current_code
    local error_log

    ensure_playwright_config

    while [[ $attempt -le $max_attempts ]]; do
        log_info "Ejecutando Test: $file_path (Intento $attempt/$max_attempts)..."
        
        # Ejecutar test y capturar output/error
        set +e
        error_log=$(npx playwright test "$file_path" 2>&1)
        local status=$?
        set -e

        if [[ $status -eq 0 ]]; then
            log_success "¡El test pasó exitosamente!"
            return 0
        fi

        log_warn "El test falló. Consultando a Gemma para una corrección..."
        
        current_code=$(cat "$file_path")
        
        local sys_prompt=$(get_base_sys_prompt)
        local user_prompt="El test falló con este error: [$error_log]. Aquí está mi código: [$current_code]. Analiza el problema, corrige el código y devuelve la solución completa"

        local proposed_fix=$(call_llm_robust "$sys_prompt" "$user_prompt")
        
        # Guardar temporalmente para mostrar diff y confirmar
        local tmp_fix=$(mktemp)
        echo "$proposed_fix" > "$tmp_fix"

        echo -e "✦ Propuesta de corrección para ${BLUE}$file_path${NC}:"
        diff --color=always -u "$file_path" "$tmp_fix" || true

        read -p "✦ ¿Deseas aplicar esta corrección y volver a probar? (y/n): " confirm
        if [[ "$confirm" == "y" ]]; then
            mv "$tmp_fix" "$file_path"
            log_info "Corrección aplicada. Reintentando..."
        else
            log_warn "Corrección rechazada."
            rm -f "$tmp_fix"
            break
        fi

        attempt=$((attempt + 1))
    done

    if [[ $attempt -gt $max_attempts ]]; then
        log_error "Se alcanzó el máximo de intentos ($max_attempts) sin éxito."
    fi
    
    read -p "✦ ¿Deseas mantener los cambios aplicados durante el QA? (y/n): " final_confirm
    if [[ "$final_confirm" != "y" ]]; then
        log_info "Revirtiendo cambios (Nota: Esto requiere implementación de historial o git checkout)."
        # En un entorno real, usaríamos backups o git. Por simplicidad en este script:
        log_warn "Se recomienda usar git checkout para revertir si es necesario."
    fi
}

check_server_health() {
    local status=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout 2 "http://127.0.0.1:$PORT/health")
    if [[ "$status" != "200" ]]; then
        log_error "El servidor no responde (Status: $status). Ejecuta 'ai-serve' primero."
        exit 1
    fi
}

# ==============================================================================
# MAIN EXECUTION
# ==============================================================================

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    if [[ $# -lt 2 ]]; then
        echo -e "${RED}❌ Uso: ai \"PROMPT\" archivo1 [archivo2...]${NC}"
        exit 1
    fi

    PROMPT="$1"
    shift
    FILES="$@"

    check_server_health

    CTX=$(get_auto_context)
    SYS=$(get_base_sys_prompt)

    for file in $FILES; do
        log_info "Procesando $file con Qwen..."
        if [[ -f "$file" ]]; then
            FILE_CONTENT=$(cat "$file")
            USER="Contexto Global:\n$CTX\n\nArchivo Actual: $file\nContenido Actual:\n$FILE_CONTENT\n\nInstrucción: $PROMPT\nDevuelve solo el código modificado, sin bloques markdown ni texto extra."
        else
            USER="Contexto Global:\n$CTX\n\nDebes crear un nuevo archivo en: $file\n\nInstrucción: $PROMPT\nDevuelve solo el código del archivo nuevo, sin bloques markdown extra ni explicaciones."
        fi
        
        NEW_CODE=$(call_llm_robust "$SYS" "$USER")
        apply_changes "$file" "$NEW_CODE"
    done
fi

