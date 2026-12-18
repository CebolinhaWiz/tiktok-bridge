# TikSocket Node (Playwright) — substitui o login Python.
# Imagem oficial do Playwright já traz Chromium + dependências.
FROM mcr.microsoft.com/playwright:v1.49.0-noble
WORKDIR /app
COPY package.json ./
RUN npm install --omit=dev --no-audit --no-fund
COPY src ./src
ENV TIKSOCKET_HOME=/data TIKSOCKET_HOST=0.0.0.0 TIKSOCKET_PORT=8787
VOLUME ["/data"]
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:8787/health').then(r=>{if(!r.ok)process.exit(1)}).catch(()=>process.exit(1))"
CMD ["node", "src/server.js"]
