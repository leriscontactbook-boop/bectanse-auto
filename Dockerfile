FROM python:3.13.18-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt ./
COPY deploy/copy-trading/served206-runtime-constraints.txt ./deploy/copy-trading/served206-runtime-constraints.txt
RUN pip install --no-cache-dir -r requirements.txt -c deploy/copy-trading/served206-runtime-constraints.txt
COPY . ./

CMD ["python", "deployment_start.py"]
