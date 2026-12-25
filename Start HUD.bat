@echo off
rem Double-click to start the War Thunder HUD.
rem Keep this file in the same folder as warthunder_hud.py.

rem Put any settings you like after the = sign, for example:
rem   set OPTIONS=--ball-size 1.5 --ball-right 150 --gap 265
set OPTIONS=

title War Thunder HUD
cd /d "%~dp0"

rem Use the newest copy, in case Windows saved one as "warthunder_hud (1).py".
set "HUD="
for /f "delims=" %%F in ('dir /b /a-d /o-d "warthunder_hud*.py" 2^>nul') do if not defined HUD set "HUD=%%F"
if not defined HUD goto nofile

set "PYTHON=py"
where py >nul 2>nul
if errorlevel 1 set "PYTHON=python"
where %PYTHON% >nul 2>nul
if errorlevel 1 goto nopython

echo Starting "%HUD%"
echo Close this window to stop the HUD.
echo.
%PYTHON% "%HUD%" %OPTIONS%
if errorlevel 1 goto failed
exit /b 0

:nofile
echo Cannot find warthunder_hud.py.
echo Put this file in the same folder as it, then try again.
goto end

:nopython
echo Python is not installed. Open PowerShell and run:
echo   winget install -e --id Python.Python.3.13
goto end

:failed
echo.
echo The HUD stopped because of the problem shown above.

:end
echo.
pause
