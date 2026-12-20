@echo off
setlocal
cd /d "%~dp0"
echo === HomeCam setup ===
set PY=
for %%V in (3.13 3.12 3.14) do (
  if not defined PY (
    py -%%V -c "import sys" >nul 2>&1 && set PY=py -%%V
  )
)
if not defined PY (
  for %%P in (python3.13 python3.12 python3.14 python) do (
    if not defined PY (
      %%P -c "import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)" >nul 2>&1 && set PY=%%P
    )
  )
)
if not defined PY (
  echo.
  echo Python 3.12 or newer was not found.
  echo Install it with:   winget install Python.Python.3.13
  echo or from the Microsoft Store ^(search "Python 3.13"^), then run this again.
  pause
  exit /b 1
)
echo Using %PY%
if not exist .venv (
  %PY% -m venv .venv || goto :fail
)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip || goto :fail
python -m pip install -r requirements.txt || goto :fail
python -m pip install -r packaging\requirements-webrtc.txt || goto :fail
python -m pip install --no-deps aiortc==1.15.0 || goto :fail
echo.
echo Done! Start HomeCam with run.bat
pause
exit /b 0
:fail
echo.
echo Something went wrong during setup - copy the messages above into the chat.
pause
exit /b 1
