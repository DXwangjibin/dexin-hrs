@echo off
rem Windows 启动：双击或在命令行运行 deploy\start.bat
cd /d %~dp0..
call .venv\Scripts\activate.bat
python manage.py migrate --noinput
python manage.py collectstatic --noinput -v0
waitress-serve --listen=0.0.0.0:8000 --threads=8 config.wsgi:application
