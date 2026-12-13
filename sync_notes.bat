
@echo off
"%~dp0.venv\Scripts\python.exe" "%~dp0backend\sync_notes.py" %*
echo.
pause
if errorlevel 1 (
    echo.
    pause
)
