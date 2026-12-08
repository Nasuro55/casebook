@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0" || exit /b 1
set "CASEBOOK_PYTHON=.venv\Scripts\python.exe"
if not exist "%CASEBOOK_PYTHON%" if exist "casebook-runtime.local" set /p CASEBOOK_PYTHON=<"casebook-runtime.local"
if not exist "%CASEBOOK_PYTHON%" (
    echo 请先按 README.md 安装 Python 依赖。
    popd
    pause
    exit /b 1
)
echo 病例库源码版 http://127.0.0.1:8766/
"%CASEBOOK_PYTHON%" -B -X utf8 -m casebook.web --port 8766
set "CASEBOOK_RESULT=%ERRORLEVEL%"
popd
if not "%CASEBOOK_RESULT%"=="0" pause
exit /b %CASEBOOK_RESULT%
