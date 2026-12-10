@echo off
rem S2T QA Agent - one-click start for Windows.
rem First run: creates backend\.venv, installs the Python and Node packages and builds the UI (a few minutes).
rem Later runs: reinstalls only what changed, rebuilds the UI and starts the app on http://localhost:%PORT%.
setlocal EnableExtensions
cd /d "%~dp0"
if "%PORT%"=="" set "PORT=18080"
title S2T QA Agent (port %PORT%)

echo.
echo  S2T QA Agent - starting from %CD%
echo.

rem ---- Python 3.11 to 3.13
set "PY="
where py >nul 2>nul && py -3.13 -c "import sys" >nul 2>nul && set "PY=py -3.13"
if not defined PY where py >nul 2>nul && py -3.12 -c "import sys" >nul 2>nul && set "PY=py -3.12"
if not defined PY where py >nul 2>nul && py -3.11 -c "import sys" >nul 2>nul && set "PY=py -3.11"
if not defined PY where python >nul 2>nul && python -c "import sys; sys.exit(0 if (3,11) <= sys.version_info[:2] <= (3,13) else 1)" >nul 2>nul && set "PY=python"
if not defined PY (
  echo  [!] Python 3.11, 3.12 or 3.13 is needed. Install it from python.org - tick "Add python.exe to PATH".
  goto :fail
)

rem ---- Node.js 22.12 or newer
where node >nul 2>nul || (
  echo  [!] Node.js 22.12 or newer is needed. Install the LTS version from nodejs.org.
  goto :fail
)
node -e "const [a,b]=process.versions.node.split('.').map(Number);process.exit(a>22||(a===22&&b>=12)?0:1)" || (
  echo  [!] Node.js is too old: 22.12 or newer is needed.
  goto :fail
)

rem ---- Python packages (again only when requirements.txt changed)
if not exist "backend\.venv\Scripts\python.exe" (
  echo  [1/4] Creating the Python environment ...
  %PY% -m venv backend\.venv || goto :fail
)
fc /b "backend\requirements.txt" "backend\.venv\requirements.installed" >nul 2>nul
if errorlevel 1 (
  echo  [2/4] Installing the Python packages - this takes a few minutes the first time ...
  "backend\.venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r backend\requirements.txt || goto :fail
  copy /y "backend\requirements.txt" "backend\.venv\requirements.installed" >nul
) else (
  echo  [2/4] Python packages are up to date.
)

rem ---- Node packages (again only when package-lock.json changed)
pushd frontend
fc /b "package-lock.json" "node_modules\.package-lock.installed" >nul 2>nul
if errorlevel 1 (
  echo  [3/4] Installing the Node packages ...
  call npm ci --no-audit --no-fund || call npm install --no-audit --no-fund || (popd & goto :fail)
  copy /y "package-lock.json" "node_modules\.package-lock.installed" >nul
) else (
  echo  [3/4] Node packages are up to date.
)
echo  [4/4] Building the UI ...
call npm run build --silent || (popd & goto :fail)
popd

rem ---- Start: the backend serves the UI; the browser opens when it is up
echo.
echo  Open http://localhost:%PORT%   (this window must stay open; press Ctrl+C to stop)
echo.
start "" /min cmd /c "timeout /t 4 /nobreak >nul && start http://localhost:%PORT%"
cd backend
".venv\Scripts\python.exe" -m uvicorn app.main:app --port %PORT%
goto :eof

:fail
echo.
echo  The app could not be started. See the message above; README.md section 7 lists common problems.
pause
exit /b 1
