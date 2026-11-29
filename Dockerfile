FROM python:3.13.18-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt ./
COPY deploy/copy-trading/served206-runtime-constraints.txt ./deploy/copy-trading/served206-runtime-constraints.txt
RUN pip install --no-cache-dir -r requirements.txt -c deploy/copy-trading/served206-runtime-constraints.txt
COPY . ./

CMD ["sh", "-c", "python -m trading_journal.migrate && python campaign_release.py && exec gunicorn app:app --bind 0.0.0.0:${PORT:-8080} --workers 1 --threads 8 --worker-class gthread --keep-alive 10 --timeout 180"]
