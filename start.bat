@echo off
rem Runs the library from its source code. Most people should use the installer instead.
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
if exist .venv\ready.txt if exist "%PY%" goto run

echo Setting up for the first time. This needs the internet once.
call :make py -3
call :make python
call :make python3
if not exist "%PY%" goto nopython
"%PY%" -m pip install -r requirements.txt || goto failed
echo ok> .venv\ready.txt

:run
start "" /b cmd /c "timeout /t 3 /nobreak >nul & start http://localhost:8000"
"%PY%" app.py
pause
exit /b

:make
rem Try one Python. Some exist but can't make a usable environment, so check the result.
if exist "%PY%" exit /b
if exist .venv rmdir /s /q .venv
call %* -m venv .venv >nul 2>nul
exit /b

:nopython
echo.
echo A working Python was not found on this computer.
echo Install it from https://www.python.org/downloads/ and run this file again,
echo or use the Windows installer, which does not need Python.
pause
exit /b 1

:failed
echo.
echo The packages could not be installed. The lines above say why.
pause
exit /b 1
