
@echo off
"C:\Python Projects\ai_sorter\.venv\Scripts\python.exe" "C:\Python Projects\ai_sorter\backend\sync_notes.py" %*
if errorlevel 1 (
    echo.
    pause
)
if errorlevel 1 (
    echo.
    pause
)
