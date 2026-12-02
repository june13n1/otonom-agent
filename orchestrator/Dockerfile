FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    OTONOM_DATA_DIR=/app/data

WORKDIR /app

# Bağımlılık katmanı önce: kaynak değişince yeniden indirme olmasın.
COPY pyproject.toml ./
COPY otonom ./otonom
RUN pip install --no-cache-dir .

COPY tests ./tests

RUN useradd --create-home --uid 10001 app && mkdir -p /app/data && chown -R app:app /app
USER app

EXPOSE 8077

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8077/health')" || exit 1

CMD ["uvicorn", "otonom.api:app", "--host", "0.0.0.0", "--port", "8077"]
