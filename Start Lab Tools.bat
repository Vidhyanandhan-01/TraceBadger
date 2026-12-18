@echo off
rem TraceBadger (ECE 453 Lab Tools v4) - installs the libraries on first run, then starts the app.
cd /d "%~dp0"
py -3.12 -c "import skia, scipy, numpy, manifold3d, webview, galvo, usb, libusb_package, PIL" 1>nul 2>nul
if errorlevel 1 (
  echo Installing the libraries the first time. This takes a minute or two...
  if exist "offline\wheels\" (
    py -3.12 -m pip install --no-index --find-links offline\wheels -r requirements-lock.txt
  ) else (
    py -3.12 -m pip install -r requirements.txt
  )
  if errorlevel 1 (
    echo.
    echo Could not install. Run "Install Offline.bat", or install Python 3.12 64-bit.
    pause
    exit /b 1
  )
)
rem Windows asks for admin access here.
powershell -NoProfile -Command "Start-Process pyw -ArgumentList '-3.12','-m','ece453lab' -WorkingDirectory $pwd.Path -Verb RunAs"
