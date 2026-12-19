@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"
title Bread setup

echo.
echo ==============================================
echo   Bread setup
echo ==============================================
echo.

rem ---------- 1. Docker checks ----------
where docker >nul 2>nul
if errorlevel 1 (
    echo [X] Docker was not found.
    echo     Install Docker Desktop from https://www.docker.com/products/docker-desktop
    echo     then run this file again.
    goto :fail
)
docker info >nul 2>nul
if errorlevel 1 (
    echo [X] Docker is installed but not running.
    echo     Start Docker Desktop, wait until it says it is running, then run this file again.
    goto :fail
)
docker compose version >nul 2>nul
if errorlevel 1 (
    echo [X] "docker compose" is not available. Update Docker Desktop and try again.
    goto :fail
)
echo [OK] Docker is ready.
echo.

rem ---------- 2. Existing .env ----------
if exist ".env" (
    echo A .env file already exists.
    echo   K = Keep it and just build and start the bot
    echo   R = Replace it ^(the old one is saved as .env.bak^)
    choice /c KR /n /m "Keep or Replace? [K/R] "
    if errorlevel 2 (
        copy /y ".env" ".env.bak" >nul
        echo Old .env saved as .env.bak
        echo.
    ) else (
        goto :start
    )
)

rem ---------- 3. The token ----------
echo In the Discord Developer Portal, open your application, then Bot.
echo Turn ON both of these under Privileged Gateway Intents:
echo     - SERVER MEMBERS INTENT
echo     - MESSAGE CONTENT INTENT
echo Then press Reset Token and copy the token.
echo.

:collect
set "TOKEN="
set /p "TOKEN=Paste the bot token here: "
rem trim leading spaces
for /f "tokens=* delims= " %%a in ("!TOKEN!") do set "TOKEN=%%a"
rem trim trailing spaces
:trim
if defined TOKEN if "!TOKEN:~-1!"==" " (
    set "TOKEN=!TOKEN:~0,-1!"
    goto :trim
)
if not defined TOKEN (
    echo     The token cannot be empty.
    goto :collect
)
echo(!TOKEN!| findstr /r /x "[A-Za-z0-9_-][A-Za-z0-9_-]*\.[A-Za-z0-9_-][A-Za-z0-9_-]*\.[A-Za-z0-9_-][A-Za-z0-9_-]*" >nul
if errorlevel 1 (
    echo     That does not look like a bot token ^(three parts separated by dots^).
    choice /c YN /n /m "    Use it anyway? [Y/N] "
    if errorlevel 2 goto :collect
)

rem ---------- 4. Write .env ----------
> ".env" echo DISCORD_TOKEN=!TOKEN!
if errorlevel 1 (
    echo [X] Could not write .env in this folder.
    goto :fail
)
echo.
echo [OK] .env written. It stays on this computer and is not committed to git.

rem ---------- 5. Build and start ----------
:start
echo.
if not exist "data" mkdir "data"
echo Building and starting the bot. The first build can take a few minutes...
echo.
docker compose up -d --build
if errorlevel 1 (
    echo.
    echo [X] docker compose failed. Read the messages above.
    goto :fail
)

echo.
echo Waiting a few seconds for the bot to log in...
timeout /t 10 /nobreak >nul
echo.
echo ---------- Last log lines ----------
docker compose logs --tail 25
echo ------------------------------------
echo.

set "RUNNING="
for /f %%i in ('docker compose ps --status running -q 2^>nul') do set "RUNNING=1"
if not defined RUNNING (
    echo [X] The bot is not running. Check the log lines above.
    echo     Most common causes: a wrong token, or an intent that is not turned on.
    echo     Fix the problem, then run this file again.
    goto :fail
)

echo [OK] Bread is running.
echo.
echo ==== Add Bread to a server ====
echo Open this link in your browser:
docker compose logs 2>nul | findstr /c:"Invite link"
echo.
echo Then, in the server, an administrator types:   /setup start
echo Bread builds the categories, channels and staff role by itself.
echo.
echo Useful commands ^(run them in this folder^):
echo     docker compose logs -f      show the live log
echo     docker compose down         stop the bot
echo     setup.bat                   rebuild ^(choose K to keep your token^)
echo.
pause
exit /b 0

:fail
echo.
pause
exit /b 1
