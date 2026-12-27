@echo off
cd /d "%~dp0"
if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo [提示] 已自动生成 .env，请按需填写大模型与云之家配置。
)
py -m uvicorn app.main:app --host 0.0.0.0 --port 8765
