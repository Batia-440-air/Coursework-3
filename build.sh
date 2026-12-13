#!/usr/bin/env bash
# Сборка на Render: зависимости, статические файлы, миграции и демо-данные.
set -o errexit

pip install -r requirements.txt
python manage.py collectstatic --no-input
python manage.py migrate --no-input

if [ "$DETMIR_RESEED" = "1" ]; then
  python manage.py seed_demo            # перезалить демо-данные заново
else
  python manage.py seed_if_empty        # заполнить только пустую базу
fi
