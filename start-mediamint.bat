@echo off
cd /d D:\MediaMint\backend
start "MediaMint API" cmd /k "..\venv\Scripts\activate && uvicorn main:app --host 127.0.0.1 --port 8000"
start "MediaMint Tunnel" cmd /k "cloudflared tunnel --url http://127.0.0.1:8000"