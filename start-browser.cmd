@echo off
setlocal
cd /d "%~dp0" || exit /b 1
where uv >nul 2>&1 || (echo Install uv first. & goto failed)
where npm >nul 2>&1 || (echo Install Node.js and npm first. & goto failed)
if not defined MUSE_BROWSER_LOGIN (
    set "MUSE_BROWSER_LOGIN=edge"
    if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "MUSE_BROWSER_LOGIN=chrome"
    if exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" set "MUSE_BROWSER_LOGIN=chrome"
)
pushd web || goto failed
if not exist "node_modules\@radix-ui\colors\teal.css" (
    call npm ci
    if errorlevel 1 goto failed
)
call npm run build
if errorlevel 1 goto failed
popd
echo Open the local console URL printed below, then go to Account Management.
uv run --locked --with selenium==4.55.0 muse-connect run --host 127.0.0.1
if errorlevel 1 goto failed
exit /b 0

:failed
echo MuseConnect could not start. See the error above.
pause
exit /b 1
