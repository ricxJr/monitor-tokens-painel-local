@echo off
rem Gera dist\monitor-tokens.exe e dist\statusline-captura.exe (precisa de Python 3 e do PyInstaller).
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
%PY% -m PyInstaller --version >nul 2>nul || %PY% -m pip install pyinstaller || (pause & exit /b 1)

%PY% -m PyInstaller --noconfirm --clean --onefile --name monitor-tokens ^
  --add-data "%~dp0index.html;." --add-data "%~dp0pricing.json;." --add-data "%~dp0vendor;vendor" ^
  --workpath build --specpath build --distpath dist "%~dp0server.py" || (pause & exit /b 1)
%PY% -m PyInstaller --noconfirm --onefile --name statusline-captura ^
  --workpath build --specpath build --distpath dist "%~dp0statusline-captura.py" || (pause & exit /b 1)

copy /y README.md dist\ >nul
if not exist dist\pastas.txt copy /y pastas.txt dist\ >nul
echo.
echo Pronto: dist\monitor-tokens.exe  e  dist\statusline-captura.exe
