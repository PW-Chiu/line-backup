@echo off
chcp 65001 >nul
title LINE 備份工具
cd /d "%~dp0程式" || (echo 找不到「程式」資料夾，請把整個工具一起解壓縮。& pause & exit /b 1)

rem ---- 找 Python 3.10 以上
set PY=
where py >nul 2>nul && set PY=py -3
if not defined PY (where python >nul 2>nul && set PY=python)
if not defined PY goto nopython
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>nul || goto nopython

rem ---- 第一次（或套件不見了）：安裝套件、設定登入時自動開啟
%PY% -c "import pywinauto, win32com, psutil, requests, cryptography, PIL, numpy, pymupdf, ezdxf" >nul 2>nul
if errorlevel 1 (
  echo 第一次使用，正在安裝需要的套件（大約 1～3 分鐘，只需要一次）...
  %PY% -m pip install --disable-pip-version-check -r requirements.txt
  if errorlevel 1 (echo. & echo 套件安裝失敗，請確認網路正常後再點一次「設定.bat」。& pause & exit /b 1)
)
if not exist "data\installed.txt" (
  echo 設定登入 Windows 時自動開啟「閒置自動備份」和「看檔 App」...
  %PY% maintenance.py startup
  if not exist data mkdir data
  echo ok> "data\installed.txt"
)

rem ---- 打開設定頁面（只有這台電腦能用）
echo 正在打開設定頁面...
set PYW=
where pyw >nul 2>nul && set PYW=pyw -3
if not defined PYW (where pythonw >nul 2>nul && set PYW=pythonw)
if not defined PYW set PYW=%PY%
start "" %PYW% settings.py
exit /b 0

:nopython
echo 找不到 Python 3.10 以上的版本。
echo 請到 https://www.python.org/downloads/ 下載安裝，安裝時記得勾選「Add python.exe to PATH」，
echo 裝好後再點一次「設定.bat」。
start "" https://www.python.org/downloads/
pause
exit /b 1
