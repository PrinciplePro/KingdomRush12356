@echo off
setlocal
set "REPO_ROOT=%~dp0.."
for %%I in ("%REPO_ROOT%") do set "REPO_ROOT=%%~fI"
set "LUA_PATH=%REPO_ROOT%\adapters\kr2\?.lua;%REPO_ROOT%\adapters\love2d_common\?.lua;;"

if "%~1"=="" (
    echo [launch_kr2] ERROR: No target executable provided.
    echo [launch_kr2] Steam Launch Options: "%~f0" %%command%%
    exit /b 2
)

%* -custom_script kr_ai_bridge -windowed
exit /b %ERRORLEVEL%
