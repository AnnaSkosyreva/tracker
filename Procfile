web: sh -c "alembic upgrade head && gunicorn --bind 0.0.0.0:$PORT --workers 2 --threads 4 app:app"
