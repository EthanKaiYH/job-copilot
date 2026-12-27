@echo off
chcp 65001 >nul
REM 停止 Job Copilot 前后端（按监听端口查找进程）
set BACKEND_PORT=8018
set FRONTEND_PORT=5174

REM 注意：findstr 必须带 /r /c，否则会把 TIME_WAIT 等无进程行也匹配进来（输出 PID=0 噪音）。
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":%BACKEND_PORT% .*LISTENING"') do (
  echo 停止后端进程 PID=%%p（含子进程）
  taskkill /F /T /PID %%p >nul 2>&1
)
REM uvicorn --reload 的 reloader 父进程被杀后，工作子进程可能仍占端口，兜底清理
for /f "tokens=2" %%p in ('wmic process where "Name='python.exe' and CommandLine like '%%uvicorn%%'" get ProcessId 2^>nul ^| findstr /r "^[0-9]"') do (
  taskkill /F /T /PID %%p >nul 2>&1
)
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /r /c:":%FRONTEND_PORT% .*LISTENING"') do (
  echo 停止前端进程 PID=%%p（含子进程）
  taskkill /F /T /PID %%p >nul 2>&1
)
echo 完成。
pause
