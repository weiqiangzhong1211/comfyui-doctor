@echo off
chcp 65001 >nul
title ComfyUI 体检

echo.
echo   ===========================================
echo    ComfyUI 体检 - 查装不上 / 跑不动 / 出图慢
echo   ===========================================
echo.
echo   不联网，不上传任何东西，只读你本机的文件和日志。
echo.

set PY=
where python >nul 2>nul && set PY=python
if "%PY%"=="" where py >nul 2>nul && set PY=py
if "%PY%"=="" (
  echo   [X] 没找到 Python。
  echo       ComfyUI 便携版自带 Python，可以这样跑：
  echo       ComfyUI目录\python_embeded\python.exe doctor.py
  echo.
  pause & exit /b 1
)

echo   如果自动找不到 ComfyUI，把安装目录拖进来再回车；
echo   能自动找到就直接回车。
set "ROOT="
set /p ROOT=  ComfyUI 目录：
set "ROOT=%ROOT:"=%"

echo.
if "%ROOT%"=="" (
  %PY% "%~dp0doctor.py"
) else (
  %PY% "%~dp0doctor.py" --root "%ROOT%"
)

echo.
pause
