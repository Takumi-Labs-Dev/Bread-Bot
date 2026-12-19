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

rem ---------- 3. Reminders ----------
echo Before you continue, make sure that in the Discord Developer Portal
echo ^(your application, Bot page^) you turned ON both of these:
echo     - SERVER MEMBERS INTENT
echo     - MESSAGE CONTENT INTENT
echo.
echo To copy IDs: Discord, User Settings, Advanced, turn on Developer Mode.
echo Then right-click a server, channel, category or role and choose Copy ID.
echo.
echo Paste each value and press Enter.
echo.

:collect
call :ask DISCORD_TOKEN        "Bot token"                                  token
call :ask GUILD_ID             "Server ID"                                  id
call :ask TRADE_CATEGORY_ID    "Trade CATEGORY ID (category A)"             id
call :ask TRADE_CHANNEL_ID     "Trade CHANNEL ID (channel A, panel and posts)" id
call :ask TICKET_CATEGORY_ID   "Ticket CATEGORY ID (category B)"            id
call :ask STAFF_ROLE_ID        "Staff ROLE ID"                              id
call :ask LOG_CHANNEL_ID       "Log CHANNEL ID (staff only)"                id

rem ---------- 4. Confirm ----------
set "SHOWN=!DISCORD_TOKEN:~0,6!...!DISCORD_TOKEN:~-4!"
echo.
echo ---------------- Summary ----------------
echo   DISCORD_TOKEN       !SHOWN!
echo   GUILD_ID            !GUILD_ID!
echo   TRADE_CATEGORY_ID   !TRADE_CATEGORY_ID!
echo   TRADE_CHANNEL_ID    !TRADE_CHANNEL_ID!
echo   TICKET_CATEGORY_ID  !TICKET_CATEGORY_ID!
echo   STAFF_ROLE_ID       !STAFF_ROLE_ID!
echo   LOG_CHANNEL_ID      !LOG_CHANNEL_ID!
echo -----------------------------------------
choice /c YN /n /m "Is this correct? [Y/N] "
if errorlevel 2 (
    echo.
    echo OK, let's enter them again.
    echo.
    goto :collect
)

rem ---------- 5. Write .env ----------
> ".env" (
    echo DISCORD_TOKEN=!DISCORD_TOKEN!
    echo GUILD_ID=!GUILD_ID!
    echo TRADE_CATEGORY_ID=!TRADE_CATEGORY_ID!
    echo TRADE_CHANNEL_ID=!TRADE_CHANNEL_ID!
    echo TICKET_CATEGORY_ID=!TICKET_CATEGORY_ID!
    echo STAFF_ROLE_ID=!STAFF_ROLE_ID!
    echo LOG_CHANNEL_ID=!LOG_CHANNEL_ID!
)
if errorlevel 1 (
    echo [X] Could not write .env in this folder.
    goto :fail
)
echo.
echo [OK] .env written. It stays on this computer and is not committed to git.

rem ---------- 6. Build and start ----------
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
timeout /t 8 /nobreak >nul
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
echo Useful commands ^(run them in this folder^):
echo     docker compose logs -f      show the live log
echo     docker compose down         stop the bot
echo     setup.bat                   rebuild ^(choose K to keep your settings^)
echo.
pause
exit /b 0

:fail
echo.
pause
exit /b 1

rem ---------------------------------------------------------------
rem :ask NAME "Prompt text" KIND     KIND is id or token
rem Sets the variable NAME. Repeats until the value looks right.
rem ---------------------------------------------------------------
:ask
set "ANSWER="
set /p "ANSWER=%~2: "
rem trim leading spaces
for /f "tokens=* delims= " %%a in ("!ANSWER!") do set "ANSWER=%%a"
rem trim trailing spaces
:trim
if defined ANSWER if "!ANSWER:~-1!"==" " (
    set "ANSWER=!ANSWER:~0,-1!"
    goto :trim
)
if not defined ANSWER (
    echo     This cannot be empty.
    goto :ask
)
if /i "%~3"=="id" (
    echo(!ANSWER!| findstr /r /x "[0-9][0-9]*" >nul
    if errorlevel 1 (
        echo     An ID is only digits, for example 123456789012345678.
        goto :ask
    )
)
if /i "%~3"=="token" (
    echo(!ANSWER!| findstr /r /x "[A-Za-z0-9_-][A-Za-z0-9_-]*\.[A-Za-z0-9_-][A-Za-z0-9_-]*\.[A-Za-z0-9_-][A-Za-z0-9_-]*" >nul
    if errorlevel 1 (
        echo     That does not look like a bot token ^(three parts separated by dots^).
        choice /c YN /n /m "    Use it anyway? [Y/N] "
        if errorlevel 2 goto :ask
    )
)
set "%~1=!ANSWER!"
exit /b 0
