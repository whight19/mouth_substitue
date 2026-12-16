@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==========================================
echo   嘴替 MouthSubstitute - 打包
echo ==========================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 没有找到 .venv，请先运行 install.bat。
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m pip show pyinstaller >nul 2>nul
if errorlevel 1 (
    echo [1/3] 安装 PyInstaller ...
    ".venv\Scripts\python.exe" -m pip install pyinstaller
    if errorlevel 1 (
        echo [错误] PyInstaller 安装失败。
        pause
        exit /b 1
    )
) else (
    echo [1/3] 已安装 PyInstaller。
)

echo.
echo [2/3] 清理旧构建并重新打包 ...
if exist "dist\MouthSubstitute\data" (
    if exist ".build_data_backup" rmdir /s /q ".build_data_backup"
    xcopy "dist\MouthSubstitute\data" ".build_data_backup" /E /I /Y >nul
)
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean MouthSubstitute.spec
if errorlevel 1 (
    echo.
    echo [错误] 打包失败，请把上面的报错发给我。
    pause
    exit /b 1
)

if exist ".build_data_backup" (
    xcopy ".build_data_backup" "dist\MouthSubstitute\data" /E /I /Y >nul
    rmdir /s /q ".build_data_backup"
)
if not exist "dist\MouthSubstitute\data" (
    mkdir "dist\MouthSubstitute\data" >nul 2>nul
    if exist "data\config.json" copy /y "data\config.json" "dist\MouthSubstitute\data\config.json" >nul
    if exist "data\voices.json" copy /y "data\voices.json" "dist\MouthSubstitute\data\voices.json" >nul
    if exist "data\icon.ico" copy /y "data\icon.ico" "dist\MouthSubstitute\data\icon.ico" >nul
)
if exist "start_rvc.bat" copy /y "start_rvc.bat" "dist\MouthSubstitute\start_rvc.bat" >nul

echo.
echo [3/3] 完成。
echo 输出目录：dist\MouthSubstitute
echo 主程序：  dist\MouthSubstitute\MouthSubstitute.exe
echo.
echo 注意：RVC 服务不包含在 exe 里，仍需单独运行 start_rvc.bat。
pause
