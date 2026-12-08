#!/bin/sh
set -eu

cd "$(dirname "$0")"
export DJANGO_SETTINGS_MODULE=config.production

python manage.py migrate --noinput
python manage.py collectstatic --noinput
exec gunicorn config.wsgi:application --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-2}" --threads "${WEB_THREADS:-4}" --access-logfile -
