@echo off
setlocal enabledelayedexpansion

set "SCRIPT_DIR=%~dp0"
for %%I in ("%~dp0..") do set "PROJECT_ROOT=%%~fI"

rem Cargar variables desde .env si existe
if exist "%PROJECT_ROOT%\.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%PROJECT_ROOT%\.env") do (
        set "line=%%A"
        if not "!line:~0,1!"=="#" (
            if not "%%B"=="" set "%%A=%%B"
        )
    )
)

if not defined PORT set "PORT=1234"
if not defined MODEL_FILE set "MODEL_FILE=local-model"

set "ANTHROPIC_BASE_URL=http://127.0.0.1:%PORT%"
set "ANTHROPIC_AUTH_TOKEN=local"
set "ANTHROPIC_API_KEY="
set "ANTHROPIC_MODEL=%MODEL_FILE%"
set "ANTHROPIC_DEFAULT_SONNET_MODEL=%MODEL_FILE%"
set "ANTHROPIC_DEFAULT_HAIKU_MODEL=%MODEL_FILE%"
set "ANTHROPIC_DEFAULT_OPUS_MODEL=%MODEL_FILE%"

rem Optimizaciones dinamicas para Claude Code con llama-server
set "CLAUDE_CODE_ATTRIBUTION_HEADER=0"
set "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1"

if not defined AI_CTX_SIZE set "AI_CTX_SIZE=65536"
set "CLAUDE_CODE_MAX_CONTEXT_TOKENS=%AI_CTX_SIZE%"

rem Auto-compact al 82% del contexto para evitar llegar al limite abruptamente
set /a "COMPACT_WIN=%AI_CTX_SIZE% * 82 / 100"
set "CLAUDE_CODE_AUTO_COMPACT_WINDOW=%COMPACT_WIN%"

rem Sin limites cortos de espera para modelos locales (evita falsos reintentos durante prefill/thinking largos; 2147483647ms = max 32-bit)
set "API_TIMEOUT_MS=2147483647"
set "CLAUDE_STREAM_FIRST_BYTE_TIMEOUT_MS=1800000"
set "CLAUDE_STREAM_IDLE_TIMEOUT_MS=1800000"
set "CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS=1800000"
set "CLAUDE_SLOW_FIRST_BYTE_MS=1800000"
set "CLAUDE_CODE_CONNECT_TIMEOUT_MS=600000"
set "CLAUDE_ENABLE_STREAM_WATCHDOG=0"
set "CLAUDE_ENABLE_BYTE_WATCHDOG=0"
set "CLAUDE_CODE_MAX_RETRIES=10"

rem Sincronizar presupuesto de razonamiento (thinking) con llama-server (2048 max en high para evitar 15m/turno)
set "MAX_THINKING_TOKENS=0"
if /i "%AI_REASONING%"=="on" (
    set "MAX_THINKING_TOKENS=1024"
    if /i "%AI_THINKING_LEVEL%"=="high" set "MAX_THINKING_TOKENS=2048"
    if defined AI_THINKING_BUDGET set "MAX_THINKING_TOKENS=%AI_THINKING_BUDGET%"
)

echo [AI-CLAUDE] Conectando Claude Code al servidor local (http://127.0.0.1:%PORT%)...
echo [AI-CLAUDE] Modelo configurado: %MODEL_FILE%
echo.

if /i "%~1"=="--help" goto :direct_claude
if /i "%~1"=="-h" goto :direct_claude
if /i "%~1"=="--version" goto :direct_claude
if /i "%~1"=="-v" goto :direct_claude

set "PY_BIN="
if exist "%PROJECT_ROOT%\venv\Scripts\python.exe" set "PY_BIN=%PROJECT_ROOT%\venv\Scripts\python.exe"
if not defined PY_BIN for %%X in (python.exe) do set "PY_BIN=%%~$PATH:X"

if defined PY_BIN if exist "%SCRIPT_DIR%ai-claude-proxy.py" (
    "%PY_BIN%" "%SCRIPT_DIR%ai-claude-proxy.py" %*
    exit /b !ERRORLEVEL!
)

:direct_claude
claude %*
