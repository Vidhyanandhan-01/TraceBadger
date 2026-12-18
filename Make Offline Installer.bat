@echo off
rem TraceBadger (ECE 453 Lab Tools v4) - makes the offline installer. Run this on a PC WITH internet and Python 3.12 (64-bit).
rem It fills the "offline" folder (Python, WebView2, Visual C++ runtime and Cypress driver installers, every library as a wheel),
rem checks that the wheels install with no internet, and zips everything to
rem   dist\TraceBadger Offline Installer.zip
rem Copy that zip to the fresh PC, unzip it, and double-click "Install Offline.bat".
setlocal
cd /d "%~dp0"
set "OFF=%~dp0offline"
set "STAGE=%~dp0build\offline_stage\TraceBadger Offline Installer"
set "ZIP=%~dp0dist\TraceBadger Offline Installer.zip"

py -3.12 -c "import sys" 1>nul 2>nul || (echo This needs Python 3.12 64-bit with the py launcher. & goto :fail)
if not exist "%OFF%\wheels" mkdir "%OFF%\wheels"

echo [1/7] Libraries (pinned in requirements-lock.txt)
py -3.12 -m pip wheel --disable-pip-version-check --no-deps -r requirements-lock.txt -w "%OFF%\wheels" || goto :fail

echo [2/7] Python 3.12.10 installer
if not exist "%OFF%\python-3.12.10-amd64.exe" (
  curl.exe -L -f -o "%OFF%\python-3.12.10-amd64.exe" https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe || goto :fail
)

echo [3/7] WebView2 runtime installer (standalone, x64)
if not exist "%OFF%\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" (
  curl.exe -L -f -o "%OFF%\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" "https://go.microsoft.com/fwlink/?linkid=2124701" || goto :fail
)

echo [4/7] Visual C++ runtime installer (x64)
if not exist "%OFF%\vc_redist.x64.exe" (
  curl.exe -L -f -o "%OFF%\vc_redist.x64.exe" https://aka.ms/vs/17/release/vc_redist.x64.exe || goto :fail
)

echo [5/7] Cypress USB driver installer (copied from the ComMarker Studio folder)
if not exist "%OFF%\CypressDriverInstaller.exe" (
  if exist "%~dp0..\..\ComMarker_Studio\CypressDriverInstaller.exe" (
    copy /y "%~dp0..\..\ComMarker_Studio\CypressDriverInstaller.exe" "%OFF%\" >nul || goto :fail
  ) else (
    echo       WARNING: CypressDriverInstaller.exe not found. Copy it from the ComMarker Studio folder into "offline".
  )
)

echo [6/7] Checking the wheels install with no internet (in a throwaway venv)
if exist "build\offline_check" rmdir /s /q "build\offline_check"
py -3.12 -m venv "build\offline_check" || goto :fail
"build\offline_check\Scripts\python.exe" -m pip install -q --disable-pip-version-check --no-index --find-links "%OFF%\wheels" -r requirements-lock.txt || goto :fail
"build\offline_check\Scripts\python.exe" -c "import skia, scipy, numpy, manifold3d, webview, galvo, usb, libusb_package, PIL, PyInstaller" || goto :fail
rmdir /s /q "build\offline_check"

echo [7/7] Zipping
if exist "build\offline_stage" rmdir /s /q "build\offline_stage"
robocopy . "%STAGE%" /E /XD build dist __pycache__ .git /XF *.pyc /NFL /NDL /NJH /NJS /NP >nul
if errorlevel 8 goto :fail
if not exist dist mkdir dist
powershell -NoProfile -Command "Compress-Archive -Force -Path '%STAGE%' -DestinationPath '%ZIP%'" || goto :fail
rmdir /s /q "build\offline_stage"
echo.
echo Made: %ZIP%
echo On the fresh PC: unzip it, open the folder and double-click "Install Offline.bat".
pause
exit /b 0

:fail
echo.
echo Failed - see the messages above.
pause
exit /b 1
