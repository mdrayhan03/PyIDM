@echo off
setlocal

echo ==========================================
echo   PyIDM Manager - Windows Build Script
echo ==========================================
echo.

REM 1. Check for bundled FFmpeg
if not exist "bin\ffmpeg.exe" (
    echo [WARNING] bin\ffmpeg.exe not found.
    echo           Put ffmpeg.exe and ffprobe.exe in bin\ to bundle FFmpeg.
    echo           Continuing build without bundled FFmpeg...
    echo.
)

REM 2. Locate Inno Setup Compiler (ISCC.exe)
set "ISCC_CMD="
where iscc >nul 2>&1
if %errorlevel%==0 (
    set "ISCC_CMD=iscc"
) else if exist "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" (
    set "ISCC_CMD=%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe"
) else if exist "%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" (
    set "ISCC_CMD=%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe"
) else if exist "%ProgramFiles%\Inno Setup 6\ISCC.exe" (
    set "ISCC_CMD=%ProgramFiles%\Inno Setup 6\ISCC.exe"
)

if "%ISCC_CMD%"=="" (
    echo [WARNING] Inno Setup (ISCC.exe^) not found.
    echo           Install it with: winget install JRSoftware.InnoSetup
    echo           Continuing with PyInstaller build only (will skip .exe installer^)...
    echo.
)

REM 3. Build standalone app with PyInstaller
echo ==^> Running PyInstaller...
poetry run pyinstaller pyidm.spec --clean --noconfirm
if errorlevel 1 (
    echo.
    echo [ERROR] PyInstaller build failed.
    pause
    exit /b 1
)

REM 4. Compile installer.iss if Inno Setup is available
if not "%ISCC_CMD%"=="" (
    echo.
    echo ==^> Compiling installer.iss with Inno Setup...
    "%ISCC_CMD%" installer.iss
    if errorlevel 1 (
        echo.
        echo [ERROR] Inno Setup compilation failed.
        pause
        exit /b 1
    )
    echo.
    echo ==^> Done! Installer ready at: Output\PyIDM-Setup.exe
) else (
    echo.
    echo ==^> Done! App ready at: dist\PyIDM\PyIDM.exe (skipped installer^)
)

echo.
pause
endlocal