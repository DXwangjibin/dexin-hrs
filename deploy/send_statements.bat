@echo off
rem Windows 任务计划程序每天运行一次
cd /d %~dp0..
call .venv\Scripts\activate.bat
python manage.py send_statements --scheduled >> logs\statements.log 2>&1
