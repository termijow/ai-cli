#!/bin/bash
# ==============================================================================
# AI-CLI PRESET MANAGER - Gestión y Carga de Presets por Modelo
# ==============================================================================

# Localizar directorio raíz de forma portable
_PRESETS_SOURCE="${BASH_SOURCE[0]:-$0}"
_CLEAN_PRESETS="${_PRESETS_SOURCE//\\//}"
_LIB_DIR="${_CLEAN_PRESETS%/*}"
[[ "$_LIB_DIR" == "$_CLEAN_PRESETS" ]] && _LIB_DIR="."
_LIB_DIR="$(cd -P "$_LIB_DIR" >/dev/null 2>&1 && pwd -P)"
PROJECT_ROOT="$(cd -P "$_LIB_DIR/.." >/dev/null 2>&1 && pwd -P)"
if [[ -z "$PROJECT_ROOT" || "$PROJECT_ROOT" == "//" || "$PROJECT_ROOT" == "/" ]] && [[ -n "$AI_CLI_ROOT" ]]; then
    PROJECT_ROOT="$AI_CLI_ROOT"
fi
PRESETS_DIR="$PROJECT_ROOT/presets"

mkdir -p "$PRESETS_DIR"

# Obtener nombre base del modelo (sin extensión .gguf ni sufijo -00001-of-0000N)
get_model_stem() {
    local m="$1"
    local base=$(basename "$m")
    base="${base%.gguf}"
    echo "$base" | sed -E 's/-[0-9]{5}-of-[0-9]{5}$//'
}

# Localizar archivo de preset correspondiente a un modelo
find_preset_file() {
    local model_file="$1"
    local stem=$(get_model_stem "$model_file")
    
    # 1. Búsqueda exacta por stem.conf
    if [[ -f "$PRESETS_DIR/$stem.conf" ]]; then
        echo "$PRESETS_DIR/$stem.conf"
        return 0
    fi

    # 2. Búsqueda con .gguf.conf
    if [[ -f "$PRESETS_DIR/$model_file.conf" ]]; then
        echo "$PRESETS_DIR/$model_file.conf"
        return 0
    fi

    # 3. Búsqueda por coincidencia de prefijo (heurística inteligente con globbing de Bash)
    shopt -s nullglob
    local match=""
    if [[ "$stem" =~ Qwen3\.5-0\.8B|qwen.*0\.8b|qwen.*0_8b ]]; then
        for f in "$PRESETS_DIR"/*Qwen3.5-0.8B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Qwen3\.5-4B|qwen.*4b ]]; then
        for f in "$PRESETS_DIR"/*Qwen3.5-4B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Qwen3\.5-9B|qwen.*9b ]]; then
        for f in "$PRESETS_DIR"/*Qwen3.5-9B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Qwen4-35B|qwen4.*35b ]]; then
        for f in "$PRESETS_DIR"/*Qwen4-35B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Qwen3\.6-35B|qwen.*35b ]]; then
        for f in "$PRESETS_DIR"/*Qwen3.6-35B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Qwen3\.8-27B|qwen.*27b ]]; then
        for f in "$PRESETS_DIR"/*Qwen3.8-27B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ gemma-4-26B|gemma.*26b ]]; then
        for f in "$PRESETS_DIR"/*gemma-4-26B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ gemma-4-E4B|gemma.*4b ]]; then
        for f in "$PRESETS_DIR"/*gemma-4-E4B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ gemma-4-E2B|gemma.*2b ]]; then
        for f in "$PRESETS_DIR"/*gemma-4-E2B*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Ling-3\.0|ling.*3 ]]; then
        for f in "$PRESETS_DIR"/*Ling-3.0*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ MiniCPM5|minicpm5 ]]; then
        for f in "$PRESETS_DIR"/*MiniCPM5*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Nanbeige|nanbeige ]]; then
        for f in "$PRESETS_DIR"/*Nanbeige*.conf; do match="$f"; break; done
    elif [[ "$stem" =~ Ternary-Bonsai|bonsai ]]; then
        for f in "$PRESETS_DIR"/*Ternary-Bonsai*.conf; do match="$f"; break; done
    fi

    if [[ -n "$match" && -f "$match" ]]; then
        echo "$match"
        return 0
    fi

    # 4. Fallback default
    if [[ -f "$PRESETS_DIR/default.conf" ]]; then
        echo "$PRESETS_DIR/default.conf"
        return 0
    fi

    echo ""
    return 1
}

# Cargar variables de un preset
load_preset_vars() {
    local preset_file="$1"
    
    # Valores por defecto de seguridad
    PRESET_NAME="Por defecto"
    PRESET_DESC="Configuración estándar"
    PRESET_GPU_LAYERS=35
    PRESET_CTX_SIZE=4096
    PRESET_REASONING="off"
    PRESET_THINKING_LEVEL="off"
    PRESET_BATCH_SIZE=512
    PRESET_UBATCH_SIZE=256
    PRESET_CACHE_TYPE_K="q4_0"
    PRESET_CACHE_TYPE_V="q4_0"
    PRESET_THREADS=""
    PRESET_ESTIMATED_TOKS="~30 tok/s"
    PRESET_MODEL_REPO=""
    PRESET_TEMPERATURE="0.2"
    PRESET_MTP="off"
    PRESET_MTP_DRAFT_MAX="2"
    PRESET_SPEC_TYPE="none"
    PRESET_MODEL_DRAFT=""
    PRESET_SPEC_DRAFT_N_MAX="3"
    PRESET_FIT="on"
    PRESET_MMPROJ=""
    PRESET_TOP_P=""
    PRESET_TOP_K=""
    PRESET_MIN_P=""
    PRESET_PRESENCE_PENALTY=""
    PRESET_OVERRIDE_TENSOR=""
    PRESET_LOAD_MODE=""
    PRESET_LAZY_MODE=""
    PRESET_MOE_CACHE_MIB=""

    if [[ -f "$preset_file" ]]; then
        # Sourced en subshell para no colisionar con el entorno principal si no se desea,
        # pero aquí cargamos directo con parsing seguro
        while IFS='=' read -r key val || [[ -n "$key" ]]; do
            # Ignorar comentarios y líneas vacías
            [[ "$key" =~ ^[[:space:]]*# ]] && continue
            [[ -z "$key" ]] && continue
            
            key=$(echo "$key" | tr -d '[:space:]')
            # Quitar comillas del valor
            val=$(echo "$val" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^["'"'"']//' -e 's/["'"'"']$//')
            
            case "$key" in
                AI_PRESET_NAME)        PRESET_NAME="$val" ;;
                AI_PRESET_DESC)        PRESET_DESC="$val" ;;
                AI_GPU_LAYERS)         PRESET_GPU_LAYERS="$val" ;;
                AI_CTX_SIZE)           PRESET_CTX_SIZE="$val" ;;
                AI_REASONING)          PRESET_REASONING="$val" ;;
                AI_THINKING_LEVEL)     PRESET_THINKING_LEVEL="$val" ;;
                AI_BATCH_SIZE)         PRESET_BATCH_SIZE="$val" ;;
                AI_UBATCH_SIZE)        PRESET_UBATCH_SIZE="$val" ;;
                AI_CACHE_TYPE_K)       PRESET_CACHE_TYPE_K="$val" ;;
                AI_CACHE_TYPE_V)       PRESET_CACHE_TYPE_V="$val" ;;
                AI_THREADS)            PRESET_THREADS="$val" ;;
                AI_MAX_TOKENS)         PRESET_MAX_TOKENS="$val" ;;
                AI_TEMPERATURE)        PRESET_TEMPERATURE="$val" ;;
                AI_MTP)
                    PRESET_MTP="$val"
                    if [[ "$val" == "on" && ( -z "$PRESET_SPEC_TYPE" || "$PRESET_SPEC_TYPE" == "none" ) ]]; then
                        PRESET_SPEC_TYPE="draft-mtp"
                    fi
                    ;;
                AI_MTP_DRAFT_MAX)
                    PRESET_MTP_DRAFT_MAX="$val"
                    PRESET_SPEC_DRAFT_N_MAX="$val"
                    ;;
                AI_SPEC_TYPE)          PRESET_SPEC_TYPE="$val" ;;
                AI_MODEL_DRAFT)        PRESET_MODEL_DRAFT="$val" ;;
                AI_SPEC_DRAFT_N_MAX)   PRESET_SPEC_DRAFT_N_MAX="$val" ;;
                AI_FIT)                PRESET_FIT="$val" ;;
                AI_MMPROJ)             PRESET_MMPROJ="$val" ;;
                AI_TOP_P)              PRESET_TOP_P="$val" ;;
                AI_TOP_K)              PRESET_TOP_K="$val" ;;
                AI_MIN_P)              PRESET_MIN_P="$val" ;;
                AI_PRESENCE_PENALTY)   PRESET_PRESENCE_PENALTY="$val" ;;
                AI_OVERRIDE_TENSOR)    PRESET_OVERRIDE_TENSOR="$val" ;;
                AI_LOAD_MODE)          PRESET_LOAD_MODE="$val" ;;
                AI_LAZY_MODE)          PRESET_LAZY_MODE="$val" ;;
                AI_MOE_CACHE_MIB)      PRESET_MOE_CACHE_MIB="$val" ;;
                AI_ESTIMATED_TOKS)     PRESET_ESTIMATED_TOKS="$val" ;;
                MODEL_REPO)            PRESET_MODEL_REPO="$val" ;;
            esac
        done < "$preset_file"
    fi
}

# Guardar o actualizar un preset en el repositorio
save_model_preset() {
    local model_file="$1"
    local preset_name="$2"
    local preset_desc="$3"
    local gpu_layers="$4"
    local ctx_size="$5"
    local reasoning="$6"
    local thinking_level="$7"
    local batch_size="$8"
    local ubatch_size="$9"
    local cache_k="${10:-f16}"
    local cache_v="${11:-f16}"
    local estimated_toks="${12:-60+ tok/s}"
    local model_repo="${13:-local/$model_file}"
    local max_tokens="${14:-${AI_MAX_TOKENS:-8192}}"
    local temp="${15:-${AI_TEMPERATURE:-0.2}}"
    local mtp="${16:-${AI_MTP:-off}}"
    local spec_type="${17:-${AI_SPEC_TYPE:-none}}"
    local model_draft="${18:-${AI_MODEL_DRAFT:-}}"
    local spec_draft_n_max="${19:-${AI_SPEC_DRAFT_N_MAX:-3}}"
    local fit="${20:-${AI_FIT:-on}}"
    local mmproj="${21:-${AI_MMPROJ:-}}"
    local top_p="${22:-${AI_TOP_P:-}}"
    local top_k="${23:-${AI_TOP_K:-}}"

    local stem=$(get_model_stem "$model_file")
    local target_file="$PRESETS_DIR/$stem.conf"

    cat <<EOF > "$target_file"
# ==============================================================================
# PRESET DE RENDIMIENTO PARA: $model_file
# Generado automáticamente por AI-CLI Presets Manager
# ==============================================================================

AI_PRESET_NAME="$preset_name"
AI_PRESET_DESC="$preset_desc"
AI_ESTIMATED_TOKS="$estimated_toks"

# Configuración del Modelo
MODEL_FILE="$model_file"
MODEL_REPO="$model_repo"

# Configuración GPU / VRAM (RX 6600 8GB)
AI_GPU_LAYERS=$gpu_layers
AI_CTX_SIZE=$ctx_size
AI_BATCH_SIZE=$batch_size
AI_UBATCH_SIZE=$ubatch_size

# Formato de KV Cache (f16 = máxima velocidad / q4_0 = ahorro de VRAM para contextos gigantes)
AI_CACHE_TYPE_K=$cache_k
AI_CACHE_TYPE_V=$cache_v

# Razonamiento / Thinking
AI_REASONING=$reasoning
AI_THINKING_LEVEL=$thinking_level

# Límite de salida, muestreo y MTP
AI_MAX_TOKENS=$max_tokens
AI_TEMPERATURE=$temp
AI_MTP=$mtp

# Speculative Decoding / MTP / Visión
AI_SPEC_TYPE="$spec_type"
AI_MODEL_DRAFT="$model_draft"
AI_SPEC_DRAFT_N_MAX=$spec_draft_n_max
AI_FIT="$fit"
AI_MMPROJ="$mmproj"
AI_TOP_P="$top_p"
AI_TOP_K="$top_k"
EOF

    echo "$target_file"
}

# Aplicar preset a .env
apply_preset_to_env_file() {
    local model_file="$1"
    local env_file="$2"
    
    local preset_file=$(find_preset_file "$model_file")
    if [[ -z "$preset_file" || ! -f "$preset_file" ]]; then
        return 1
    fi

    load_preset_vars "$preset_file"

    # Actualizar variables en .env
    sed -i "s|^MODEL_FILE=.*|MODEL_FILE=$model_file|" "$env_file"
    [[ -n "$PRESET_MODEL_REPO" ]] && sed -i "s|^MODEL_REPO=.*|MODEL_REPO=$PRESET_MODEL_REPO|" "$env_file"
    sed -i "s|^AI_GPU_LAYERS=.*|AI_GPU_LAYERS=$PRESET_GPU_LAYERS|" "$env_file"
    
    if grep -q "^AI_CTX_SIZE=" "$env_file"; then
        sed -i "s|^AI_CTX_SIZE=.*|AI_CTX_SIZE=$PRESET_CTX_SIZE|" "$env_file"
    else
        echo "AI_CTX_SIZE=$PRESET_CTX_SIZE" >> "$env_file"
    fi

    if grep -q "^AI_REASONING=" "$env_file"; then
        sed -i "s|^AI_REASONING=.*|AI_REASONING=$PRESET_REASONING|" "$env_file"
    else
        echo "AI_REASONING=$PRESET_REASONING" >> "$env_file"
    fi

    if grep -q "^AI_THINKING_LEVEL=" "$env_file"; then
        sed -i "s|^AI_THINKING_LEVEL=.*|AI_THINKING_LEVEL=$PRESET_THINKING_LEVEL|" "$env_file"
    else
        echo "AI_THINKING_LEVEL=$PRESET_THINKING_LEVEL" >> "$env_file"
    fi

    # Batch / Cache vars
    if grep -q "^AI_BATCH_SIZE=" "$env_file"; then
        sed -i "s|^AI_BATCH_SIZE=.*|AI_BATCH_SIZE=$PRESET_BATCH_SIZE|" "$env_file"
    else
        echo "AI_BATCH_SIZE=$PRESET_BATCH_SIZE" >> "$env_file"
    fi

    if grep -q "^AI_UBATCH_SIZE=" "$env_file"; then
        sed -i "s|^AI_UBATCH_SIZE=.*|AI_UBATCH_SIZE=$PRESET_UBATCH_SIZE|" "$env_file"
    else
        echo "AI_UBATCH_SIZE=$PRESET_UBATCH_SIZE" >> "$env_file"
    fi

    if grep -q "^AI_CACHE_TYPE_K=" "$env_file"; then
        sed -i "s|^AI_CACHE_TYPE_K=.*|AI_CACHE_TYPE_K=$PRESET_CACHE_TYPE_K|" "$env_file"
    else
        echo "AI_CACHE_TYPE_K=$PRESET_CACHE_TYPE_K" >> "$env_file"
    fi

    if grep -q "^AI_CACHE_TYPE_V=" "$env_file"; then
        sed -i "s|^AI_CACHE_TYPE_V=.*|AI_CACHE_TYPE_V=$PRESET_CACHE_TYPE_V|" "$env_file"
    else
        echo "AI_CACHE_TYPE_V=$PRESET_CACHE_TYPE_V" >> "$env_file"
    fi

    if [[ -n "$PRESET_MAX_TOKENS" ]]; then
        if grep -q "^AI_MAX_TOKENS=" "$env_file"; then
            sed -i "s|^AI_MAX_TOKENS=.*|AI_MAX_TOKENS=$PRESET_MAX_TOKENS|" "$env_file"
        else
            echo "AI_MAX_TOKENS=$PRESET_MAX_TOKENS" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_TEMPERATURE" ]]; then
        if grep -q "^AI_TEMPERATURE=" "$env_file"; then
            sed -i "s|^AI_TEMPERATURE=.*|AI_TEMPERATURE=$PRESET_TEMPERATURE|" "$env_file"
        else
            echo "AI_TEMPERATURE=$PRESET_TEMPERATURE" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_MTP" ]]; then
        if grep -q "^AI_MTP=" "$env_file"; then
            sed -i "s|^AI_MTP=.*|AI_MTP=$PRESET_MTP|" "$env_file"
        else
            echo "AI_MTP=$PRESET_MTP" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_MTP_DRAFT_MAX" ]]; then
        if grep -q "^AI_MTP_DRAFT_MAX=" "$env_file"; then
            sed -i "s|^AI_MTP_DRAFT_MAX=.*|AI_MTP_DRAFT_MAX=$PRESET_MTP_DRAFT_MAX|" "$env_file"
        else
            echo "AI_MTP_DRAFT_MAX=$PRESET_MTP_DRAFT_MAX" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_SPEC_TYPE" ]]; then
        if grep -q "^AI_SPEC_TYPE=" "$env_file"; then
            sed -i "s|^AI_SPEC_TYPE=.*|AI_SPEC_TYPE=$PRESET_SPEC_TYPE|" "$env_file"
        else
            echo "AI_SPEC_TYPE=$PRESET_SPEC_TYPE" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_MODEL_DRAFT" ]]; then
        if grep -q "^AI_MODEL_DRAFT=" "$env_file"; then
            sed -i "s|^AI_MODEL_DRAFT=.*|AI_MODEL_DRAFT=$PRESET_MODEL_DRAFT|" "$env_file"
        else
            echo "AI_MODEL_DRAFT=$PRESET_MODEL_DRAFT" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_SPEC_DRAFT_N_MAX" ]]; then
        if grep -q "^AI_SPEC_DRAFT_N_MAX=" "$env_file"; then
            sed -i "s|^AI_SPEC_DRAFT_N_MAX=.*|AI_SPEC_DRAFT_N_MAX=$PRESET_SPEC_DRAFT_N_MAX|" "$env_file"
        else
            echo "AI_SPEC_DRAFT_N_MAX=$PRESET_SPEC_DRAFT_N_MAX" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_FIT" ]]; then
        if grep -q "^AI_FIT=" "$env_file"; then
            sed -i "s|^AI_FIT=.*|AI_FIT=$PRESET_FIT|" "$env_file"
        else
            echo "AI_FIT=$PRESET_FIT" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_MMPROJ" ]]; then
        if grep -q "^AI_MMPROJ=" "$env_file"; then
            sed -i "s|^AI_MMPROJ=.*|AI_MMPROJ=$PRESET_MMPROJ|" "$env_file"
        else
            echo "AI_MMPROJ=$PRESET_MMPROJ" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_TOP_P" ]]; then
        if grep -q "^AI_TOP_P=" "$env_file"; then
            sed -i "s|^AI_TOP_P=.*|AI_TOP_P=$PRESET_TOP_P|" "$env_file"
        else
            echo "AI_TOP_P=$PRESET_TOP_P" >> "$env_file"
        fi
    fi

    if [[ -n "$PRESET_TOP_K" ]]; then
        if grep -q "^AI_TOP_K=" "$env_file"; then
            sed -i "s|^AI_TOP_K=.*|AI_TOP_K=$PRESET_TOP_K|" "$env_file"
        else
            echo "AI_TOP_K=$PRESET_TOP_K" >> "$env_file"
        fi
    fi

    for _pair in \
        "AI_MIN_P:$PRESET_MIN_P" \
        "AI_PRESENCE_PENALTY:$PRESET_PRESENCE_PENALTY" \
        "AI_OVERRIDE_TENSOR:$PRESET_OVERRIDE_TENSOR" \
        "AI_LOAD_MODE:$PRESET_LOAD_MODE" \
        "AI_LAZY_MODE:$PRESET_LAZY_MODE" \
        "AI_MOE_CACHE_MIB:$PRESET_MOE_CACHE_MIB"
    do
        local _k="${_pair%%:*}"
        local _v="${_pair#*:}"
        if grep -q "^${_k}=" "$env_file"; then
            sed -i "s|^${_k}=.*|${_k}=${_v}|" "$env_file"
        elif [[ -n "$_v" ]]; then
            echo "${_k}=${_v}" >> "$env_file"
        fi
    done

    return 0
}
