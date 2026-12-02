# syntax=docker/dockerfile:1
# Debian 12 (bookworm) sabitlendi: güncel "3.12-slim" etiketi trixie'ye kaydı ve
# orada libgtk-3-0/libasound2 gibi adlar t64 paketlerine dönüştü. Camoufox'un
# dokümante ettiği kütüphane adları bookworm'da birebir mevcut.
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CAMOUFOX_HEADLESS=1 \
    HOME=/home/app \
    PORT=8088

# Camoufox/Firefox çalışma zamanı bağımlılıkları (Camoufox dokümanlarındaki set).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        fonts-liberation \
        fonts-noto-color-emoji \
        libgtk-3-0 \
        libasound2 \
        libdbus-glib-1-2 \
        libxt6 \
        libx11-xcb1 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libnss3 \
        libnspr4 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Bağımlılık katmanı yalnızca requirements.txt değişince yeniden kurulur.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Tarayıcı önbelleği non-root kullanıcının HOME dizininde olsun.
RUN useradd --create-home --uid 1000 app \
    && chown -R app:app /app
USER app

# Tarayıcı ikilisini imajın içine indir; çalışma anında indirme gerekmez.
RUN python -m camoufox fetch

COPY --chown=app:app server.py ./

EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8088') + '/health', timeout=5)"

CMD ["sh", "-c", "exec uvicorn server:app --host 0.0.0.0 --port ${PORT:-8088}"]
