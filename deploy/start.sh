#!/usr/bin/env bash
# Linux 启动：bash deploy/start.sh
set -e
cd "$(dirname "$0")/.."
source .venv/bin/activate
python manage.py migrate --noinput
python manage.py collectstatic --noinput -v0
exec waitress-serve --listen=0.0.0.0:8000 --threads=8 config.wsgi:application
