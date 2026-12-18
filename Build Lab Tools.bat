@echo off
rem ECE 453 Lab Tools v4 - builds a standalone Windows app (no Python needed on the lab PC).
rem Output: dist\ECE453 Lab Tools\ECE453 Lab Tools.exe, plus a zip of that folder.
cd /d "%~dp0"
py -3 -m pip install -r requirements.txt pyinstaller || goto :fail
py -3 -m PyInstaller --noconfirm --clean --windowed --uac-admin --onedir --name "ECE453 Lab Tools" ^
  --distpath dist --workpath build\pyinstaller --specpath build ^
  --add-data "%~dp0ece453lab\ui;ece453lab\ui" ^
  --add-data "%~dp0ece453lab\text_polys.json;ece453lab" ^
  --add-data "%~dp0ece453lab\omnix_cal_plate_v5_M5.stl;ece453lab" ^
  --collect-all webview --collect-all skia --collect-all manifold3d ^
  --collect-all libusb_package --collect-all galvo ^
  --hidden-import ece453lab.bsl ^
  packaging\launch.py || goto :fail
copy /y README.md "dist\ECE453 Lab Tools\README.md" >nul
powershell -NoProfile -Command "Compress-Archive -Force -Path 'dist\ECE453 Lab Tools' -DestinationPath 'dist\ECE453 Lab Tools.zip'" || goto :fail
echo.
echo Built: dist\ECE453 Lab Tools\ECE453 Lab Tools.exe  and  dist\ECE453 Lab Tools.zip
exit /b 0
:fail
echo.
echo Build failed - see the messages above.
pause
exit /b 1
