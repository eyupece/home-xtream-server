@echo off
chcp 65001 >nul
title Ev Xtream Sunucusu
cd /d "%~dp0"
where py >nul 2>nul && (py server.py & goto son)
where python >nul 2>nul && (python server.py & goto son)
echo Python bulunamadi. https://www.python.org/downloads/ adresinden kurun
echo (kurulumda "Add python.exe to PATH" kutusunu isaretleyin).
:son
pause
