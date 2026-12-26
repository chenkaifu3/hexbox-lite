@echo off
chcp 65001 >nul
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw "%~dp0eval_tim_benchmark_gui.py"
) else (
    python "%~dp0eval_tim_benchmark_gui.py"
    if %errorlevel% neq 0 pause
)
