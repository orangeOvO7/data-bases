@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
if exist "%~dp0.venv\Scripts\python.exe" goto install
python -c "import sys;sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul
if not errorlevel 1 goto createpython
py -3 -c "import sys;sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul
if not errorlevel 1 goto createpy
echo Python 3.9 or newer was not found.
exit /b 1
:createpython
python -m venv "%~dp0.venv"
if errorlevel 1 exit /b 1
goto install
:createpy
py -3 -m venv "%~dp0.venv"
if errorlevel 1 exit /b 1
:install
if /I "%~1"=="--online" goto online
"%~dp0.venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-cache-dir --no-index --find-links "%~dp0vendor\wheels" --require-hashes -r "%~dp0requirements-offline.txt"
if errorlevel 1 echo Offline installation failed. For another Python version, try Setup.cmd --online.
exit /b %ERRORLEVEL%
:online
"%~dp0.venv\Scripts\python.exe" -m pip install --disable-pip-version-check --no-cache-dir --index-url https://pypi.org/simple -r "%~dp0requirements.txt"
exit /b %ERRORLEVEL%
