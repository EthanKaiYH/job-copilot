@echo off
REM ============================================================
REM  Job Copilot 一键启动（Windows）
REM  双击运行：缺哪个起哪个（后端 / 前端各开一个新窗口），最后打开浏览器。
REM  两个端口都已在监听时不重复启动，只打开浏览器。
REM
REM  注意：本文件必须保持 CRLF 行尾（.gitattributes 已声明 *.bat text eol=crlf）。
REM  LF 行尾会让 cmd 把 start 那几行解析错，表现就是双击之后"什么都没发生"。
REM ============================================================
setlocal
chcp 65001 >nul

set BACKEND_PORT=8018
set FRONTEND_PORT=5174
set REPO=%~dp0

if not exist "%REPO%.env" (
  echo [错误] 未找到 .env，请先复制 .env.example 为 .env 并填入 DASHSCOPE_API_KEY 与 MySQL 配置。
  pause
  exit /b 1
)

REM 解释器优先级：环境变量 JOB_COPILOT_PYTHON -> 本机常见 conda/anaconda 位置
REM -> 仓库 .venv -> PATH 里的 python。按自己机器的实际情况增删候选路径。
if defined JOB_COPILOT_PYTHON set PYTHON=%JOB_COPILOT_PYTHON%
if not defined PYTHON set PYTHON=E:\anaconda\python.exe
if not exist "%PYTHON%" set PYTHON=F:\conda\python.exe
if not exist "%PYTHON%" set PYTHON=%REPO%.venv\Scripts\python.exe
if not exist "%PYTHON%" set PYTHON=python

set BACKEND_UP=0
set FRONTEND_UP=0
netstat -ano | findstr /r /c:":%BACKEND_PORT% .*LISTENING" >nul
if not errorlevel 1 set BACKEND_UP=1
netstat -ano | findstr /r /c:":%FRONTEND_PORT% .*LISTENING" >nul
if not errorlevel 1 set FRONTEND_UP=1

if "%BACKEND_UP%"=="1" (
  echo [1/3] 后端已在端口 %BACKEND_PORT% 运行，跳过启动。
) else (
  echo [1/3] 启动后端 FastAPI（端口 %BACKEND_PORT%，解释器 %PYTHON%）...
  start "JobCopilot-Backend" cmd /k "cd /d %REPO%backend && %PYTHON% -m uvicorn app.main:app --host 127.0.0.1 --port %BACKEND_PORT%"
)

if "%FRONTEND_UP%"=="1" (
  echo [2/3] 前端已在端口 %FRONTEND_PORT% 运行，跳过启动。
) else (
  echo [2/3] 启动前端 Vite（端口 %FRONTEND_PORT%）...
  if not exist "%REPO%frontend\node_modules" (
    echo        首次运行，先安装前端依赖（约 1 分钟）...
    pushd "%REPO%frontend"
    call npm install --no-audit --no-fund
    popd
  )
  start "JobCopilot-Frontend" cmd /k "cd /d %REPO%frontend && npm run dev"
)

echo [3/3] 等待服务就绪并打开浏览器...
if "%BACKEND_UP%%FRONTEND_UP%"=="11" (
  ping -n 2 127.0.0.1 >nul
) else (
  ping -n 11 127.0.0.1 >nul
)
start "" http://localhost:%FRONTEND_PORT%/

echo.
echo 启动完成（已在运行的不会重复启动）。
echo   前端:       http://localhost:%FRONTEND_PORT%/
echo   接口文档:   http://localhost:%BACKEND_PORT%/docs
echo   停止服务:   运行 stop.bat，或直接关闭上面两个命令行窗口
pause