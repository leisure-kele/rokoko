@echo off
REM --------------------------------------------------------------------------
REM X-Glove multimodal data collection - backend one-click launcher.
REM Plain ASCII only - Windows cmd default codepage (GBK) mangles UTF-8 Chinese.
REM
REM Prerequisites:
REM   1. ManusSdkClient.exe built OR Python 3.8+ available (default: Python path)
REM   2. Manus Core running in Local mode
REM   3. SteamVR running, Vive Trackers paired
REM   4. npm install done (backend/node_modules/ exists)
REM --------------------------------------------------------------------------

setlocal

REM Auto-launch the standalone Manus client (Python or C++) so skeleton data
REM is published on UDP:9001 without needing Unity open.
set "MANUS_SDK_ENABLED=1"

REM Optional overrides - uncomment to change defaults:
REM set "MANUS_SDK_BACKEND=python"
REM set "MANUS_CONNECTION_MODE=local"
REM set "MANUS_SEND_RATE=60"
REM set "MANUS_USER_ID=0"
REM set "VIVE_RATE=60"

echo.
echo ============================================================
echo  SSR Multimodal Data Collection - Backend Launcher
echo  MANUS_SDK_ENABLED = %MANUS_SDK_ENABLED%
echo ============================================================
echo.

cd /d "%~dp0"
call npm start

endlocal
