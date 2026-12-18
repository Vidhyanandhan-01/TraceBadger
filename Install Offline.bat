@echo off
rem TraceBadger (ECE 453 Lab Tools v4) - offline install on a fresh Windows 10/11 PC (64-bit). No internet needed.
rem Installs Python 3.12, the WebView2 runtime, the Visual C++ runtime and the Cypress laser driver (each only if missing), and all the libraries
rem from the "offline" folder, then builds the app and puts a shortcut on the Desktop.
rem Make the "offline" folder first, on a PC with internet, with "Make Offline Installer.bat".
setlocal
cd /d "%~dp0"
set "OFF=%~dp0offline"
set "PYSETUP=%OFF%\python-3.12.10-amd64.exe"
set "WV2SETUP=%OFF%\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
set "VCSETUP=%OFF%\vc_redist.x64.exe"
set "CYSETUP=%OFF%\CypressDriverInstaller.exe"
set "PYDEFAULT=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"

if not exist "%OFF%\wheels\" (
  echo The "offline" folder is missing. Make it with "Make Offline Installer.bat" on a PC with internet.
  goto :fail
)

echo [1/6] Python 3.12
rem The wheels are for 64-bit x86 Python 3.12 only (win-amd64). A 32-bit or ARM64 Python 3.12 cannot use them
rem (pip says the libraries are not found), so only accept a win-amd64 one, else install the bundled Python.
set "PYEXE="
for /f "delims=" %%i in ('py -3.12 -c "import sys, sysconfig; print(sys.executable if sysconfig.get_platform() == 'win-amd64' else '')" 2^>nul') do set "PYEXE=%%i"
if not defined PYEXE if exist "%PYDEFAULT%" set "PYEXE=%PYDEFAULT%"
if not defined PYEXE (
  if not exist "%PYSETUP%" (
    echo Python 3.12 is not installed and the Python installer is missing from the "offline" folder.
    goto :fail
  )
  echo       Installing Python 3.12 for this user. A progress bar appears; this takes a minute...
  "%PYSETUP%" /passive InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_test=0 Shortcuts=0
  if exist "%PYDEFAULT%" set "PYEXE=%PYDEFAULT%"
)
if not defined PYEXE (
  echo Python 3.12 could not be installed.
  goto :fail
)
echo       Using %PYEXE%

echo [2/6] WebView2 runtime (draws the app window)
call :has_webview2
if errorlevel 1 (
  if not exist "%WV2SETUP%" (
    echo       WebView2 is not installed, and its installer is not in the "offline" folder.
    echo       It is too big for the git repo. Get it from the offline installer zip at
    echo         https://github.com/Vidhyanandhan-01/TraceBadger/releases
    echo       or from https://developer.microsoft.com/microsoft-edge/webview2 ^(Evergreen Standalone, x64^),
    echo       put it in the "offline" folder as MicrosoftEdgeWebView2RuntimeInstallerX64.exe and run this again.
    goto :fail
  )
  echo       Installing WebView2. Windows asks for admin access; choose Yes...
  powershell -NoProfile -Command "exit (Start-Process -FilePath '%WV2SETUP%' -ArgumentList '/silent','/install' -Verb RunAs -Wait -PassThru).ExitCode"
  call :has_webview2
  if errorlevel 1 (
    echo       WebView2 could not be installed.
    goto :fail
  )
) else (
  echo       Already installed.
)

echo [3/6] Visual C++ runtime (skia needs msvcp140.dll)
if exist "%SystemRoot%\System32\msvcp140.dll" (
  echo       Already installed.
) else (
  if not exist "%VCSETUP%" (
    echo       The Visual C++ runtime is not installed and vc_redist.x64.exe is missing from the "offline" folder.
    goto :fail
  )
  echo       Installing the Visual C++ runtime. Windows asks for admin access; choose Yes...
  powershell -NoProfile -Command "exit (Start-Process -FilePath '%VCSETUP%' -ArgumentList '/install','/quiet','/norestart' -Verb RunAs -Wait -PassThru).ExitCode"
  if not exist "%SystemRoot%\System32\msvcp140.dll" (
    echo       The Visual C++ runtime could not be installed.
    goto :fail
  )
)

echo [4/6] Cypress USB driver (the Omni X laser connects through it)
pnputil /enum-drivers 2>nul | find /i "cyusb3.inf" >nul
if not errorlevel 1 (
  echo       Already installed.
) else if exist "%CYSETUP%" (
  echo       Installing the Cypress driver. Windows asks for admin access; choose Yes, then follow its window...
  powershell -NoProfile -Command "Start-Process -FilePath '%CYSETUP%' -Verb RunAs -Wait"
  pnputil /enum-drivers 2>nul | find /i "cyusb3.inf" >nul
  if errorlevel 1 echo       WARNING: the Cypress driver is still not installed. The app works, but the Laser tab will not see the laser.
) else (
  echo       WARNING: CypressDriverInstaller.exe is not in the "offline" folder. The app works, but the Laser tab
  echo       needs the driver: install it from the ComMarker Studio folder.
)

echo [5/6] Libraries (from offline\wheels)
"%PYEXE%" -m pip install --disable-pip-version-check --no-index --find-links "%OFF%\wheels" -r requirements-lock.txt || goto :fail

echo [6/6] Building the app
call "%~dp0Build Lab Tools.bat" nopause || goto :fail

set "EXE=%~dp0dist\TraceBadger\TraceBadger.exe"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\TraceBadger.lnk'); $s.TargetPath='%EXE%'; $s.WorkingDirectory='%~dp0dist\TraceBadger'; $s.IconLocation='%EXE%,0'; $s.Save(); if (-not (Test-Path -LiteralPath $s.FullName)) { exit 1 }"
if errorlevel 1 (
  set "SC=The Desktop shortcut could not be made. Start the app with:"
) else (
  set "SC=Start the app from the TraceBadger shortcut on the Desktop, or run:"
)
echo.
echo Done. %SC%
echo   %EXE%
pause
exit /b 0

:has_webview2
rem WebView2 registers its version ("pv") under EdgeUpdate, for all users or for this user.
for %%k in ("HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" "HKCU\Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}") do (
  for /f "tokens=3" %%v in ('reg query %%k /v pv 2^>nul ^| find "pv"') do if not "%%v"=="0.0.0.0" exit /b 0
)
exit /b 1

:fail
echo.
echo Install failed - see the messages above.
pause
exit /b 1
