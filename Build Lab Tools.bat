@echo off
rem TraceBadger (ECE 453 Lab Tools v4) - builds a standalone Windows app (no Python needed on the lab PC).
rem Output: dist\TraceBadger\TraceBadger.exe, plus a zip of that folder.
rem If the "offline" folder is here, the libraries come from it (no internet); otherwise from PyPI.
setlocal
cd /d "%~dp0"
set "PYRUN=py -3.12"
if defined PYEXE set PYRUN="%PYEXE%"
if exist "offline\wheels\" (
  %PYRUN% -m pip install --disable-pip-version-check --no-index --find-links offline\wheels -r requirements-lock.txt || goto :fail
) else (
  %PYRUN% -m pip install -r requirements.txt pyinstaller || goto :fail
)
%PYRUN% -m PyInstaller --noconfirm --clean --windowed --uac-admin --onedir --name "TraceBadger" ^
  --icon "%~dp0ece453lab\ui\icon.ico" ^
  --distpath dist --workpath build\pyinstaller --specpath build ^
  --add-data "%~dp0ece453lab\ui;ece453lab\ui" ^
  --add-data "%~dp0ece453lab\text_polys.json;ece453lab" ^
  --add-data "%~dp0ece453lab\omnix_cal_plate_v5_M5.stl;ece453lab" ^
  --collect-all webview --collect-all skia --collect-all manifold3d ^
  --collect-all libusb_package --collect-all galvo ^
  --hidden-import ece453lab.bsl ^
  packaging\launch.py || goto :fail
copy /y README.md "dist\TraceBadger\README.md" >nul
powershell -NoProfile -Command "Compress-Archive -Force -Path 'dist\TraceBadger' -DestinationPath 'dist\TraceBadger.zip'" || goto :fail
echo.
echo Built: dist\TraceBadger\TraceBadger.exe  and  dist\TraceBadger.zip
exit /b 0
:fail
echo.
echo Build failed - see the messages above.
if /i not "%~1"=="nopause" pause
exit /b 1
