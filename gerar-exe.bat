@echo off
rem Gera dist\monitor-tokens.exe (o app) e dist\statusline-captura.exe. Precisa de Python 3.
rem Uso: gerar-exe.bat [versao]    sem versao, o app sai como "dev" e nao se atualiza sozinho.
rem As releases publicadas no GitHub ganham o executavel pelo CI; este arquivo e para testar localmente.
chcp 65001 >nul
cd /d "%~dp0"

set "PY="
python -c "import sys" >nul 2>nul && set "PY=python"
if not defined PY (py -3 -c "import sys" >nul 2>nul && set "PY=py -3")
if not defined PY (
  echo Python 3 nao encontrado. Instale em https://www.python.org/downloads/
  pause
  exit /b 1
)
%PY% -m pip install -q -r requirements-build.txt || (pause & exit /b 1)

if "%~1"=="" (%PY% build.py) else (%PY% build.py --versao "%~1")
if errorlevel 1 (pause & exit /b 1)
