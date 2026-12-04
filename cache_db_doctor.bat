@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "SCRIPT_PATH=%~dp0app\cache_db_doctor.py"
set "PY_EXE=%~dp0.venv\Scripts\python.exe"

if not exist "%PY_EXE%" (
    where python >nul 2>nul
    if not errorlevel 1 (
        set "PY_EXE=python"
    ) else (
        echo [ERROR] Could not find ".venv\Scripts\python.exe" or "python" in PATH.
        echo Current folder: "%CD%"
        pause
        exit /b 1
    )
)

if not exist "%SCRIPT_PATH%" (
    echo [ERROR] Missing script: "%SCRIPT_PATH%"
    pause
    exit /b 1
)

:: If command-line arguments were passed directly (e.g. via drag-and-drop), run immediately
if not "%~1"=="" (
    echo Starting cache_db_doctor using "%PY_EXE%"...
    "%PY_EXE%" "%SCRIPT_PATH%" %*
    set "RC=%ERRORLEVEL%"
    echo.
    echo Finished with exit code %RC%.
    pause
    exit /b %RC%
)

:menu
cls
::echo ========================================================
::echo   Cache DB Doctor
::echo   Python : "%PY_EXE%"
::echo   Script : "%SCRIPT_PATH%"
echo ========================================================
echo   1. Audit thumbnails_cache.db (default)
echo   2. Audit specific database path (--quick)
echo   3. Preview repair without modifying (--repair --dry-run)
echo   4. Repair database with backup + VACUUM (--repair)
echo   5. Exit
echo ========================================================
choice /c 12345 /n /m "Press 1-5: "

set "SEL=%ERRORLEVEL%"
if "%SEL%"=="5" goto :quit
if "%SEL%"=="4" goto :repair
if "%SEL%"=="3" goto :dryrun
if "%SEL%"=="2" goto :quick
if "%SEL%"=="1" goto :audit
goto :menu

:audit
echo.
echo Running audit... (large DBs may take a moment during integrity_check)
"%PY_EXE%" "%SCRIPT_PATH%"
goto :end

:quick
echo.
set "DB_PATH="
set /p "DB_PATH=Enter database path (example: G:\cache\thumbnails_cache.db): "
if "%DB_PATH%"=="" set "DB_PATH=G:\cache\thumbnails_cache.db"
set "DB_PATH=%DB_PATH:"=%"
echo.
echo Running quick audit on "%DB_PATH%"...
"%PY_EXE%" "%SCRIPT_PATH%" "%DB_PATH%" --quick
goto :end

:dryrun
echo.
echo Running repair dry-run...
"%PY_EXE%" "%SCRIPT_PATH%" --repair --dry-run
goto :end

:repair
echo.
echo Running repair (backup + VACUUM)...
"%PY_EXE%" "%SCRIPT_PATH%" --repair
goto :end

:end
set "RC=%ERRORLEVEL%"
echo.
echo Command finished with exit code %RC%.
pause
goto :menu

:quit
endlocal
exit /b 0