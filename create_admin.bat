@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
set PYTHONUTF8=1

:: Always run from the repository root directory where this .bat file lives
cd /d "%~dp0"

echo ============================================================
echo   SONGNAT CRM - KHOI TAO TAI KHOAN ADMIN CHINH (RFP SEC 01)
echo ============================================================
echo.

:: Auto-detect Python (venv -> .venv -> python -> py -3)
set "PY_CMD="
if exist "%~dp0venv\Scripts\python.exe" (
    set "PY_CMD=%~dp0venv\Scripts\python.exe"
) else if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_CMD=%~dp0.venv\Scripts\python.exe"
) else (
    where python >nul 2>nul
    if !errorlevel! equ 0 (
        set "PY_CMD=python"
    ) else (
        where py >nul 2>nul
        if !errorlevel! equ 0 (
            set "PY_CMD=py -3"
        )
    )
)

if "%PY_CMD%"=="" (
    echo [LOI] Khong tim thay Python 3.12+ tren may nay.
    echo Hay cai dat Python hoac chay: pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

echo [1/2] Dang cap nhat co so du lieu (alembic upgrade head)...
%PY_CMD% -m alembic upgrade head
if %errorlevel% neq 0 (
    echo.
    echo [LOI] Khong the chay migration DB. Hay kiem tra da cai thu vien chua:
    echo       pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

echo.
echo [2/2] Khoi chay trinh tao tai khoan Admin Chinh...
echo.
%PY_CMD% scripts\create_platform_admin.py

echo.
pause
endlocal
