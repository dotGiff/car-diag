@echo off
rem car-diag runner for Windows cmd and PowerShell. Same commands as ./diag on macOS/Linux:
rem   diag.cmd list    or    diag.cmd VEHICLE TOOL [args]    or    diag.cmd run TOOL [args]
rem Uses the venv Python from setup.ps1, else the py launcher, else python. Logic is in diag.py.
setlocal
set "PY=%~dp0.venv\Scripts\python.exe"
if exist "%PY%" goto run
set "PY=py"
where py >nul 2>nul || set "PY=python"
:run
"%PY%" "%~dp0diag.py" %*
exit /b %ERRORLEVEL%
