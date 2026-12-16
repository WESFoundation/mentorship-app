@echo off
setlocal
set PORT=%1
if "%PORT%"=="" set PORT=9222

REM Detect currently running Chromium browser (Edge, Chrome, Brave, Vivaldi) and launch with CDP port
tasklist /FI "IMAGENAME eq msedge.exe" 2>NUL | find /I "msedge.exe" >NUL
if %ERRORLEVEL%==0 (
    echo Launching Microsoft Edge with debug port %PORT%...
    start "" "msedge.exe" --remote-debugging-port=%PORT%
    goto :eof
)

tasklist /FI "IMAGENAME eq chrome.exe" 2>NUL | find /I "chrome.exe" >NUL
if %ERRORLEVEL%==0 (
    echo Launching Google Chrome with debug port %PORT%...
    start "" "chrome.exe" --remote-debugging-port=%PORT%
    goto :eof
)

tasklist /FI "IMAGENAME eq brave.exe" 2>NUL | find /I "brave.exe" >NUL
if %ERRORLEVEL%==0 (
    echo Launching Brave with debug port %PORT%...
    start "" "brave.exe" --remote-debugging-port=%PORT%
    goto :eof
)

REM Fallback: launch whichever browser is installed
where msedge.exe >NUL 2>&1 && (
    start "" "msedge.exe" --remote-debugging-port=%PORT%
    goto :eof
)
where chrome.exe >NUL 2>&1 && (
    start "" "chrome.exe" --remote-debugging-port=%PORT%
    goto :eof
)
echo No supported Chromium browser found on PATH.
exit /b 1
