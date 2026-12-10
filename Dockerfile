FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# Exactly one worker: session state is held in memory per process.
CMD uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1
