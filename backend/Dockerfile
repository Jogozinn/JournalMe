FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml .
COPY app ./app
COPY alembic.ini .
COPY alembic ./alembic
COPY tools/repair_ninjatrader_replay.py ./tools/repair_ninjatrader_replay.py
RUN pip install --no-cache-dir .
RUN mkdir -p /data/storage
ENV JOURNALME_API_HOST=0.0.0.0
EXPOSE 8066
CMD ["python", "-m", "app"]
