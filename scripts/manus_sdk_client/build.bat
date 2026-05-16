@echo off
REM --------------------------------------------------------------------------
REM Build the standalone Manus SDK client.
REM
REM Environment:
REM   ManusSdkRoot   (optional) — path to a ManusSDK folder that contains
REM                  include\ and lib\ (ManusSDK.dll + ManusSDK.lib).
REM                  Defaults to ..\..\ManusSDK_v3.1.1\SDKMinimalClient_Windows\ManusSDK
REM
REM Output:
REM   bin\Release\ManusSdkClient.exe
REM   bin\Release\ManusSDK.dll      (copied by PostBuildEvent)
REM --------------------------------------------------------------------------

setlocal

set "CONFIG=%~1"
if "%CONFIG%"=="" set "CONFIG=Release"

set "SCRIPT_DIR=%~dp0"

REM Locate MSBuild via vswhere (ships with VS 2017+).
set "VSWHERE=%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe"
if not exist "%VSWHERE%" (
    echo [error] vswhere.exe not found. Install Visual Studio 2019/2022 with "Desktop development with C++".
    exit /b 1
)

for /f "usebackq tokens=*" %%i in (`"%VSWHERE%" -latest -requires Microsoft.Component.MSBuild -find MSBuild\**\Bin\MSBuild.exe`) do (
    set "MSBUILD=%%i"
)

if not defined MSBUILD (
    echo [error] MSBuild not found. Install "Desktop development with C++" workload.
    exit /b 1
)

echo Using MSBuild: %MSBUILD%
echo Building %CONFIG% x64...

"%MSBUILD%" "%SCRIPT_DIR%ManusSdkClient.vcxproj" /p:Configuration=%CONFIG% /p:Platform=x64 /m /nologo
if errorlevel 1 (
    echo [error] Build failed.
    exit /b 1
)

echo.
echo [ok] Build succeeded: %SCRIPT_DIR%bin\%CONFIG%\ManusSdkClient.exe
endlocal
