@echo off
chcp 65001 >nul
cd /d "%~dp0"
title Monitor de tokens - Claude Code

set "PY="
python -c "import sys" >nul 2>nul && set "PY=python"
if not defined PY (py -3 -c "import sys" >nul 2>nul && set "PY=py -3")
if not defined PY (
  echo.
  echo Python 3 nao encontrado ^(ou so existe o atalho da Microsoft Store^).
  echo Instale em https://www.python.org/downloads/ e marque "Add python.exe to PATH".
  echo Depois execute este arquivo de novo.
  echo.
  pause
  exit /b 1
)

echo Iniciando o monitor... deixe esta janela aberta enquanto usa o painel.
%PY% server.py %*
echo.
echo O monitor foi encerrado. Se apareceu algum erro acima, copie o texto e envie a quem mantem o painel.
pause
