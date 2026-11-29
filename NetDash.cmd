@echo off
setlocal
set "SCRIPT=%~dp0server.py"
set "PY="

if exist "C:\Python314\python.exe" set "PY=C:\Python314\python.exe"

if not defined PY (
  for /f "delims=" %%P in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
)
if not defined PY (
  for /f "delims=" %%P in ('python -c "import sys;print(sys.executable)" 2^>nul') do set "PY=%%P"
)

if not defined PY (
  echo.
  echo [NetDash] Python not found.
  echo Install Python 3.10+ from https://www.python.org/downloads/
  echo and run this file again.
  echo.
  pause
  exit /b 1
)

start "NetDash" /min "%PY%" "%SCRIPT%" --open
