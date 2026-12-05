@echo off
rem Starts Evnia Ambiglow in the tray. The first run sets up a Python environment.
cd /d "%~dp0"
if not exist .venv\Scripts\pythonw.exe (
    echo First run: setting up Python environment, this takes a minute...
    rem the py launcher only comes with the python.org installer; the
    rem Microsoft Store Python only provides "python"
    set "PY=py -3"
    where py >nul 2>nul || set "PY=python"
    call %%PY%% -m venv .venv || (echo Python 3.10+ is required: https://www.python.org/downloads/ & pause & exit /b 1)
)
rem (re)install packages on the first run and whenever requirements.txt changed
fc /b requirements.txt .venv\requirements.installed >nul 2>nul || (
    .venv\Scripts\python.exe -m pip install -q --disable-pip-version-check -r requirements.txt || (pause & exit /b 1)
    copy /y requirements.txt .venv\requirements.installed >nul
)
start "" .venv\Scripts\pythonw.exe EvniaAmbiglow.pyw %*
