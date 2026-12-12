FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin bot

COPY app ./app

USER bot

CMD ["python", "-m", "app.main"]
