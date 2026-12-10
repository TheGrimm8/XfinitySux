# Official multi-arch Python image; the app uses only the standard library.
FROM python:3.13-alpine

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# tzdata: so event-log times use your HA timezone (TZ is set by the Supervisor)
RUN apk add --no-cache tzdata

WORKDIR /app
COPY app/ /app/

LABEL io.hass.type="addon" \
      io.hass.name="Modem Watchdog"

CMD ["python3", "/app/main.py"]
