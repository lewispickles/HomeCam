@echo off
setlocal
cd /d "%~dp0"
echo === Building the HomeCam installer ===
if not exist .venv\Scripts\python.exe (
  echo Run install.bat first.
  goto :fail
)
if not exist build mkdir build
set LOG=%~dp0build\build.log
echo Build started %date% %time% > "%LOG%"

echo [1/4] Installing the packaging tool (PyInstaller)...
.venv\Scripts\python.exe -m pip install --upgrade "pyinstaller>=6.10" >> "%LOG%" 2>&1 || goto :fail

echo [2/4] Packaging HomeCam (this takes a few minutes)...
if exist build\dist\HomeCam rmdir /s /q build\dist\HomeCam
.venv\Scripts\python.exe -m PyInstaller packaging\HomeCam.spec --noconfirm --clean --distpath build\dist --workpath build\work >> "%LOG%" 2>&1 || goto :fail
if not exist build\dist\HomeCam\HomeCam.exe goto :fail

echo [3/4] Checking the packaged program...
build\dist\HomeCam\homecam-cli.exe --help > build\cli-check.txt 2>&1 || (
  type build\cli-check.txt >> "%LOG%"
  echo The packaged helper didn't start - see build\build.log
  goto :fail
)

echo [4/4] Making the installer (Inno Setup)...
call :findiscc
if not defined ISCC (
  echo Inno Setup isn't installed - installing it with winget...
  winget install -e --id JRSoftware.InnoSetup --accept-source-agreements --accept-package-agreements >> "%LOG%" 2>&1
  call :findiscc
)
if not defined ISCC (
  echo Couldn't find or install Inno Setup. Install it from https://jrsoftware.org/isdl.php and run this again.
  goto :fail
)
"%ISCC%" packaging\HomeCam.iss >> "%LOG%" 2>&1 || goto :fail

echo.
echo Done! Your installer is:
for %%F in (dist\HomeCam-Setup-*.exe) do echo   %~dp0%%F
echo BUILD OK >> "%LOG%"
explorer "%~dp0dist"
pause
exit /b 0

:findiscc
set ISCC=
for %%P in ("%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe") do (
  if not defined ISCC if exist %%P set ISCC=%%~P
)
exit /b 0

:fail
echo BUILD FAILED >> "%LOG%"
echo.
echo The build didn't finish. Tell Claude - the details are in build\build.log
pause
exit /b 1
