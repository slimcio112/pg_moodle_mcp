@echo off
REM ==========================================================
REM  pg-moodle-mcp - instalacja na Windows
REM  Uruchom dwuklikiem albo z terminala w folderze projektu.
REM ==========================================================
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [BLAD] Nie znaleziono Pythona w PATH. Zainstaluj Python 3.11+ z python.org
    echo        i zaznacz "Add python.exe to PATH".
    pause
    exit /b 1
)

python -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo [BLAD] Potrzebny jest Python 3.11 lub nowszy.
    python --version
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Tworze srodowisko .venv ...
    python -m venv .venv || goto :fail
) else (
    echo [1/3] Srodowisko .venv juz istnieje.
)

echo [2/3] Instaluje zaleznosci ...
".venv\Scripts\python.exe" -m pip install --upgrade pip -q || goto :fail
".venv\Scripts\python.exe" -m pip install -e . -q || goto :fail

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [3/3] Utworzono plik .env z szablonu.
) else (
    echo [3/3] Plik .env juz istnieje - nie ruszam go.
)

echo.
echo Gotowe. Dalej:
echo   1. .venv\Scripts\pg-moodle-mcp login
echo   2. .venv\Scripts\pg-moodle-mcp doctor
echo   3. .venv\Scripts\pg-moodle-mcp claude-config   (wklej wynik do konfiguracji Claude Desktop)
echo.
pause
exit /b 0

:fail
echo.
echo [BLAD] Instalacja nie powiodla sie - sprawdz komunikat powyzej.
pause
exit /b 1
