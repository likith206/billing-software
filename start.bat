@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "UDUPI_ADMIN_PASSWORD=9380032359"
set "UDUPI_FORCE_PASSWORD_CHANGE=1"

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":8765 " ^| findstr "LISTENING"') do taskkill /F /PID %%a >nul 2>&1

set "PYW="

where pyw >nul 2>&1 && set "PYW=pyw"
if not defined PYW (
    where pythonw >nul 2>&1 && set "PYW=pythonw"
)
if not defined PYW (
    for /d %%d in ("%LocalAppData%\Programs\Python\Python*") do (
        if exist "%%d\pythonw.exe" set "PYW=%%d\pythonw.exe"
    )
)
if not defined PYW (
    for /d %%d in ("C:\Program Files\Python*" "C:\Program Files (x86)\Python*" "C:\Python*") do (
        if exist "%%d\pythonw.exe" set "PYW=%%d\pythonw.exe"
    )
)

if defined PYW (
    start "" "%PYW%" server.py
    exit /b 0
)

where python >nul 2>&1 && (
    start "" python server.py
    exit /b 0
)

echo Python 3 (32-bit or 64-bit) was not found on this computer.
echo Please install Python 3 from https://www.python.org/downloads/windows/ and check "Add Python to PATH".
pause
