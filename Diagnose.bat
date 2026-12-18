@echo off
rem TraceBadger - collects install information into one log file, to find out why the app does not start
rem on a PC. Run it on the PC with the problem (no admin needed), then send back the diagnose_*.txt it makes.
setlocal
cd /d "%~dp0"
for /f %%t in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd_HHmmss"') do set "TS=%%t"
set "LOG=%~dp0diagnose_%TS%.txt"
echo Collecting information into %LOG% ...
echo An app window may open at the end: wait until it shows (or an error does), then close it.

> "%LOG%" (
  echo ===== Windows =====
  ver
  powershell -NoProfile -Command "(Get-CimInstance Win32_OperatingSystem).Caption + ' ' + (Get-CimInstance Win32_OperatingSystem).OSArchitecture"
  echo.
  echo ===== Folder =====
  echo %~dp0
  dir /b
  echo.
  echo ===== Pythons installed ^(py -0p^) =====
  py -0p 2>&1
  echo Processor: %PROCESSOR_ARCHITECTURE%
  echo.
  echo ===== python on PATH =====
  where python 2>&1
  where py 2>&1
  echo.
  echo ===== WebView2 runtime version =====
  reg query "HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" /v pv 2>&1
  reg query "HKCU\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" /v pv 2>&1
  echo.
  echo ===== .NET Framework release ^(528040 or more = 4.8^) =====
  reg query "HKLM\SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full" /v Release 2>&1
  echo.
  echo ===== Visual C++ runtime =====
  if exist "%SystemRoot%\System32\msvcp140.dll" (echo msvcp140.dll present) else (echo msvcp140.dll MISSING)
  echo.
  echo ===== Cypress driver =====
  pnputil /enum-drivers 2>nul | find /i "cyusb3.inf" || echo cyusb3.inf not installed
  echo.
  echo ===== Proxy settings =====
  netsh winhttp show proxy
  reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyEnable 2>&1
  reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyServer 2>&1
  reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v AutoConfigURL 2>&1
  echo.
  echo ===== Built app =====
  if exist "dist\TraceBadger\TraceBadger.exe" (for %%f in ("dist\TraceBadger\TraceBadger.exe") do echo built %%~tf, %%~zf bytes) else (echo dist\TraceBadger\TraceBadger.exe NOT built)
  echo.
)

set "PYEXE="
for /f "delims=" %%i in ('py -3.12 -c "import sys; print(sys.executable)" 2^>nul') do set "PYEXE=%%i"
if not defined PYEXE if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYEXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if defined PYEXE (
  "%PYEXE%" -I "%~dp0tools\diagnose.py" >> "%LOG%" 2>&1
) else (
  echo ===== Python 3.12 NOT FOUND ===== >> "%LOG%"
)
rem Also the Python that "Start Lab Tools.bat" uses (py -3 = the newest installed).
echo. >> "%LOG%"
echo ===== py -3 ^(the newest Python; the app needs 3.12^) ===== >> "%LOG%"
py -3 -c "import sys; print(sys.version); print(sys.executable)" >> "%LOG%" 2>&1

echo.
echo Done. Send this file back:
echo   %LOG%
pause
