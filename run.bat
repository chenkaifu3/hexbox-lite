@echo off
cd /d "%~dp0"
set "PYW=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\pythonw.exe"
set "PY=C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
if exist "%PYW%" (
    start "" "%PYW%" "%~dp0main.py"
    exit /b 0
)
if exist "%PY%" (
    "%PY%" "%~dp0main.py"
) else (
    python "%~dp0main.py"
)
if not "%errorlevel%"=="0" pause
