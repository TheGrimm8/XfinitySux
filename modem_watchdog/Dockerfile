# Official multi-arch Python image; the app uses only the standard library.
FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY app/ /app/

LABEL io.hass.type="addon" \
      io.hass.name="Modem Watchdog"

CMD ["python3", "/app/main.py"]
