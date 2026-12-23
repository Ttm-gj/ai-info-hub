@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
echo ======================================================
echo   AI 情报站（电脑三栏工作台 + 安卓桌面 PWA 本地预览）
echo ======================================================
start "" http://127.0.0.1:8780/
python backend\server.py
pause
