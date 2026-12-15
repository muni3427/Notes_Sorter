@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ============================================
echo   AI Sorter - First-Time Setup (Windows)
echo ============================================
echo.

:: 1. Check / Install Python
where python >nul 2>&1
if errorlevel 1 (
    echo [SETUP] Python not found. Installing via winget...
    winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
) else (
    echo [OK] Python is installed.
)

:: 2. Check / Install Node.js
where node >nul 2>&1
if errorlevel 1 (
    echo [SETUP] Node.js not found. Installing via winget...
    winget install -e --id OpenJS.NodeJS.LTS --accept-source-agreements --accept-package-agreements
) else (
    echo [OK] Node.js is installed.
)

:: 3. Check Ollama (assumed already installed with a local model)
where ollama >nul 2>&1
if errorlevel 1 (
    echo [WARN] Ollama not found in PATH. Install Ollama and pull a model first, or choose Rules-Only below.
) else (
    echo [OK] Ollama is installed.
)

:: Verify tools are in PATH (if just installed, user may need a fresh terminal)
where python >nul 2>&1 || (
    echo [WARN] Python was just installed. Please close this window, open a new terminal, and run setup.bat again.
    pause
    exit /b 1
)
where node >nul 2>&1 || (
    echo [WARN] Node.js was just installed. Please close this window, open a new terminal, and run setup.bat again.
    pause
    exit /b 1
)

:: 4. Create Python .venv and install dependencies
if not exist ".venv\Scripts\python.exe" (
    echo [SETUP] Creating Python virtual environment...
    python -m venv .venv
)
echo [SETUP] Installing Python dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q
".venv\Scripts\python.exe" -m pip install -r requirements.txt

:: 5. Install Node dependencies
echo [SETUP] Installing Node.js dependencies in wa_fetcher...
pushd wa_fetcher
call npm install
popd

:: 6. Detect RAM and Choose AI Model
set "TOTAL_RAM=Unknown"
for /f "usebackq delims=" %%R in (`powershell -NoProfile -Command "try { [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB) } catch { 'Unknown' }" 2^>nul`) do set "TOTAL_RAM=%%R"

echo.
echo ============================================
echo   AI Sorter - Choose Your AI Model
echo   (Detected Laptop RAM: %TOTAL_RAM% GB)
echo   (Assumes Ollama and your model are already installed)
echo ============================================
where ollama >nul 2>&1
if not errorlevel 1 (
    echo Installed Ollama models:
    ollama list
    echo.
)
echo   [1] qwen2.5:1.5b  - Lightweight (~1 GB RAM)  [Best for 8 GB RAM / laggy laptops]
echo   [2] qwen3.5:4b    - Balanced    (~3 GB RAM)  [Recommended for 16 GB+ RAM]
echo   [3] Custom        - Enter any installed Ollama model name (e.g. qwen2.5:3b, llama3.2:3b)
echo   [4] Rules-Only    - No AI       (0 GB RAM)   [Best for 4 GB RAM or slowest laptops]
echo.
set "MODEL_CHOICE="
set /p "MODEL_CHOICE=Enter choice [1-4] (default 2): "
if "%MODEL_CHOICE%"=="" set "MODEL_CHOICE=2"

set "USE_AI=true"
set "CHOSEN_MODEL=qwen3.5:4b"

if "%MODEL_CHOICE%"=="1" (
    set "CHOSEN_MODEL=qwen2.5:1.5b"
) else if "%MODEL_CHOICE%"=="2" (
    set "CHOSEN_MODEL=qwen3.5:4b"
) else if "%MODEL_CHOICE%"=="3" (
    set /p "CHOSEN_MODEL=Enter Ollama model name: "
) else if "%MODEL_CHOICE%"=="4" (
    set "USE_AI=false"
    set "CHOSEN_MODEL=qwen3.5:4b"
) else (
    echo [WARN] Invalid choice, defaulting to qwen3.5:4b.
)

if "%USE_AI%"=="true" (
    where ollama >nul 2>&1
    if errorlevel 1 (
        echo [WARN] Ollama not found in PATH. Make sure Ollama is installed and has %CHOSEN_MODEL%.
    ) else (
        ollama list | findstr /I /C:"%CHOSEN_MODEL%" >nul 2>&1
        if errorlevel 1 (
            echo [WARN] %CHOSEN_MODEL% was not found in "ollama list". Run: ollama pull %CHOSEN_MODEL%
        ) else (
            echo [OK] Model %CHOSEN_MODEL% is already installed.
        )
    )
)

:: 7. Update backend\config.yaml with chosen model and use_ai
".venv\Scripts\python.exe" -c "import yaml, pathlib; p = pathlib.Path('backend/config.yaml'); d = yaml.safe_load(p.read_text(encoding='utf-8')); d['use_ai'] = ('%USE_AI%' == 'true'); d['model'] = '%CHOSEN_MODEL%'; p.write_text(yaml.safe_dump(d, sort_keys=False, allow_unicode=True), encoding='utf-8')"

:: 8. Generate sync_notes.bat in repo root and copy to Desktop
(
    echo @echo off
    echo "%~dp0.venv\Scripts\python.exe" "%~dp0backend\sync_notes.py" %%*
    echo echo.
    echo pause
) > "%~dp0sync_notes.bat"

powershell -NoProfile -Command "$d = [Environment]::GetFolderPath('Desktop'); Copy-Item -Force '%~dp0sync_notes.bat' (Join-Path $d 'sync_notes.bat'); Write-Host ('[OK] Desktop launcher created at ' + (Join-Path $d 'sync_notes.bat'))"

echo.
echo ============================================
echo   Setup Complete!
echo ============================================
echo Run sync_notes.bat from your Desktop to download and sort your notes.
pause
