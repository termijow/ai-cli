@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "SCRIPT_DIR=%SCRIPT_DIR:\=/%"
for %%I in ("%~dp0..") do set "AI_CLI_ROOT=%%~fI"
set "AI_CLI_ROOT=%AI_CLI_ROOT:\=/%"
set "BASH_EXE="

if /i "%~1"=="claude" goto :cmd_claude
if /i "%~1"=="models" goto :cmd_models
if /i "%~1"=="select" goto :cmd_select
if /i "%~1"=="serve" goto :cmd_serve
if /i "%~1"=="benchmarks" goto :cmd_benchmarks
if /i "%~1"=="leaderboard" goto :cmd_benchmarks
if /i "%~1"=="arena" goto :cmd_arena
if /i "%~1"=="services" goto :handle_services
if /i "%~1"=="service" goto :handle_services
if /i "%~1"=="web" goto :handle_services
if /i "%~1"=="studio" goto :handle_services

if exist "%LOCALAPPDATA%\Programs\Git\bin\bash.exe" set "BASH_EXE=%LOCALAPPDATA%\Programs\Git\bin\bash.exe"
if not defined BASH_EXE if exist "C:\Program Files\Git\bin\bash.exe" set "BASH_EXE=C:\Program Files\Git\bin\bash.exe"
if not defined BASH_EXE for %%X in (bash.exe) do (set "BASH_EXE=%%~$PATH:X")

if not defined BASH_EXE (
    echo [ERROR] No se encontro Git Bash en el sistema. Instala Git o agregalo al PATH.
    exit /b 1
)

"%BASH_EXE%" "%SCRIPT_DIR%ai" %*
exit /b %ERRORLEVEL%

:cmd_claude
set "RAW=%*"
if /i "%1"=="claude" (set "TAIL=%RAW:*claude=%") else (set "TAIL=%RAW:*"claude"=%")
"%~dp0ai-claude.cmd"%TAIL%
exit /b %ERRORLEVEL%

:cmd_models
set "RAW=%*"
if /i "%1"=="models" (set "TAIL=%RAW:*models=%") else (set "TAIL=%RAW:*"models"=%")
"%~dp0ai-models.cmd"%TAIL%
exit /b %ERRORLEVEL%

:cmd_select
set "RAW=%*"
if /i "%1"=="select" (set "TAIL=%RAW:*select=%") else (set "TAIL=%RAW:*"select"=%")
"%~dp0ai-models.cmd"%TAIL%
exit /b %ERRORLEVEL%

:cmd_serve
set "RAW=%*"
if /i "%1"=="serve" (set "TAIL=%RAW:*serve=%") else (set "TAIL=%RAW:*"serve"=%")
"%~dp0ai-serve.cmd"%TAIL%
exit /b %ERRORLEVEL%

:cmd_benchmarks
start http://localhost:3094/benchmarks
exit /b 0

:cmd_arena
set "RAW=%*"
if /i "%1"=="arena" (set "TAIL=%RAW:*arena=%") else (set "TAIL=%RAW:*"arena"=%")
python "%~dp0ai-arena.py"%TAIL%
exit /b %ERRORLEVEL%

:handle_services
shift
set "PY_BIN=python"
if exist "%AI_CLI_ROOT%/venv/Scripts/python.exe" set "PY_BIN=%AI_CLI_ROOT%/venv/Scripts/python.exe"
"%PY_BIN%" "%AI_CLI_ROOT%/master.py" %1 %2 %3 %4 %5 %6 %7 %8 %9
exit /b %ERRORLEVEL%
