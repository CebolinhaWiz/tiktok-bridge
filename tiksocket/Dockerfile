# TikSocket 0.2.0 (commit fixado, sem tag no repositório oficial).
# Imagem base oficial do Playwright, igual à do Dockerfile do projeto.
FROM mcr.microsoft.com/playwright/python:v1.49.0-noble

COPY patches/ /tmp/tiksocket-patches/

# Patches locais sobre o commit pinado: verify nao pode explodir com
# page None/fechada, e submit_code nao pode reabrir LOGIN_URL no meio
# da verificacao (isso destroi o dialogo e o codigo vai para o nada).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git clone https://github.com/qiyascc/tiksocket.git /tmp/tiksocket \
    && cd /tmp/tiksocket \
    && git checkout 2d5425c1dee543fe805fbc5488579fec5c3421c6 \
    && git apply /tmp/tiksocket-patches/verify-page-guard.patch \
    && git apply /tmp/tiksocket-patches/submit-code-live-dialog.patch \
    && pip install --no-cache-dir /tmp/tiksocket \
    && playwright install chromium \
    && rm -rf /tmp/tiksocket /tmp/tiksocket-patches

ENV TIKSOCKET_HOME=/data \
    TIKSOCKET_HOST=0.0.0.0 \
    TIKSOCKET_PORT=8787

VOLUME ["/data"]

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=4)"

ENTRYPOINT ["tiksocket"]
CMD ["serve", "--listen"]
