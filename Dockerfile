FROM python:3.14-slim
WORKDIR /app
RUN pip install --no-cache-dir gunicorn==27.0.1 \
    && groupadd -g 10001 desk \
    && useradd --no-log-init -u 10001 -g 10001 desk \
    && install -d -o desk -g desk -m 0700 /data
COPY --chown=desk:desk desk /app/desk
USER desk
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DESK_DB=/data/desk.sqlite3 DESK_SECURE=1
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--worker-class", "gthread", "--workers", "1", "--threads", "32", "desk.web:create_app()"]
