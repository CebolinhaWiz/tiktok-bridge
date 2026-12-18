'use strict';
const http = require('node:http');
const fs = require('node:fs');
const { Account } = require('./account');
const { accountNameOk, HttpError } = require('./helpers');

const PORT = Number(process.env.TIKSOCKET_PORT || 8787);
const HOST = process.env.TIKSOCKET_HOST || '0.0.0.0';
const TOKEN = process.env.TIKSOCKET_TOKEN || '';
const DATA_DIR = process.env.TIKSOCKET_HOME || '/data';
const LEGACY_URL = (process.env.TIKSOCKET_LEGACY_URL || '').replace(/\/$/, '');
const streams = new Set();
const accounts = new Map();
let browserPromise = null;

function getBrowser() {
  if (!browserPromise) {
    const { chromium } = require('playwright');
    browserPromise = chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  }
  return browserPromise;
}
function emit(account, event, data) {
  const line = `data: ${JSON.stringify({ account, event, data })}\n\n`;
  for (const res of streams) { try { res.write(line); } catch {} }
}
function getAccount(name) {
  if (!accountNameOk(name)) throw new HttpError(400, 'bad_input', 'account names use letters, digits, dot, dash and underscore');
  if (!accounts.has(name)) {
    accounts.set(name, new Account(name, {
      dataDir: DATA_DIR, key: process.env.TIKSOCKET_KEY || '', timezone: process.env.TIKSOCKET_TZ,
      dmPollSeconds: process.env.TIKSOCKET_DM_POLL_SECONDS || 25, getBrowser, emit,
    }));
  }
  return accounts.get(name);
}
function sendJson(res, status, value) {
  const body = JSON.stringify(value);
  res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) });
  res.end(body);
}
async function readBody(req) {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  if (!chunks.length) return {};
  const parsed = JSON.parse(Buffer.concat(chunks).toString('utf8'));
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new HttpError(400, 'bad_input', 'JSON object expected');
  return parsed;
}
function authorized(req, url) {
  if (!TOKEN) return true;
  const given = String(req.headers.authorization || '').replace(/^Bearer\s+/i, '').trim() || url.searchParams.get('token') || '';
  return given === TOKEN;
}
async function proxyLegacy(req, res, url, rawBody) {
  if (!LEGACY_URL) throw new HttpError(501, 'not_implemented', 'endpoint ainda não implementado no Node e sem TIKSOCKET_LEGACY_URL');
  const target = LEGACY_URL + url.pathname + url.search;
  const upstream = await fetch(target, {
    method: req.method,
    headers: { Authorization: `Bearer ${TOKEN}`, 'Content-Type': req.headers['content-type'] || 'application/json' },
    body: ['GET','HEAD'].includes(req.method) ? undefined : rawBody,
  });
  const body = Buffer.from(await upstream.arrayBuffer());
  res.writeHead(upstream.status, { 'Content-Type': upstream.headers.get('content-type') || 'application/json' });
  res.end(body);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://localhost');
  try {
    if (url.pathname === '/health') return sendJson(res, 200, { ok: true, engine: 'node' });
    if (!url.pathname.startsWith('/api/')) return sendJson(res, 404, { error: 'not_found', message: 'unknown route' });
    if (!authorized(req, url)) return sendJson(res, 401, { error: 'unauthorized' });

    if (url.pathname === '/api/events' && req.method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache', Connection: 'keep-alive' });
      res.write(': connected\n\n');
      streams.add(res);
      const ping = setInterval(() => { try { res.write(': ping\n\n'); } catch {} }, 25000);
      req.on('close', () => { clearInterval(ping); streams.delete(res); });
      return;
    }
    if (url.pathname === '/api/accounts' && req.method === 'GET') {
      const names = new Set(accounts.keys());
      try { for (const entry of fs.readdirSync(DATA_DIR, { withFileTypes: true })) if (entry.isDirectory()) names.add(entry.name); } catch {}
      return sendJson(res, 200, { accounts: [...names].sort().map(name => {
        const account = getAccount(name);
        return { account: name, connected: account.state === 'open' || account.hasSavedSession(), profile: account.profile };
      }) });
    }

    const match = url.pathname.match(/^\/api\/accounts\/([^/]+)(\/.*)?$/);
    if (!match) return sendJson(res, 404, { error: 'not_found', message: 'unknown route' });
    const account = getAccount(decodeURIComponent(match[1]));
    const rest = match[2] || '';

    if (rest === '/login' && req.method === 'GET') return sendJson(res, 200, account.loginView());
    if (rest === '/login/qr' && req.method === 'POST') { await readBody(req); return sendJson(res, 200, await account.startLogin()); }
    if (rest === '/login/code' && req.method === 'POST') {
      const body = await readBody(req);
      return sendJson(res, 200, await account.submitCode(body.code || ''));
    }
    if (rest === '/login/press' && req.method === 'POST') {
      const body = await readBody(req);
      return sendJson(res, 200, await account.press(body.index || 0));
    }
    if (rest === '/login/tap' && req.method === 'POST') {
      const body = await readBody(req);
      return sendJson(res, 200, await account.tap(body.x, body.y, body.x2, body.y2));
    }
    if (rest === '/login/screenshot' && req.method === 'GET') {
      const shot = await account.screenshot();
      res.writeHead(200, { 'Content-Type': 'image/jpeg', 'Content-Length': shot.length });
      return res.end(shot);
    }
    if (rest === '/me' && req.method === 'GET') return sendJson(res, 200, await account.me());
    if (rest === '/logout' && req.method === 'POST') { await readBody(req); return sendJson(res, 200, await account.logout()); }
    if (rest === '/chats' && req.method === 'GET') return sendJson(res, 200, { chats: await account.chats() });
    const chatMatch = rest.match(/^\/chats\/([^/]+)\/messages$/);
    if (chatMatch && req.method === 'GET') return sendJson(res, 200, { messages: await account.messages(decodeURIComponent(chatMatch[1])) });
    if (chatMatch && req.method === 'POST') {
      const body = await readBody(req);
      return sendJson(res, 200, await account.sendMessage(decodeURIComponent(chatMatch[1]), body.text || ''));
    }
    // Comentários/notificações/posts e demais rotas: proxy ao legado
    // durante a migração (feature flag), nunca fingir sucesso.
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    return await proxyLegacy(req, res, url, Buffer.concat(chunks));
  } catch (err) {
    const status = err instanceof HttpError ? err.status : 502;
    const code = err instanceof HttpError ? err.code : 'unavailable';
    console.warn(`${req.method} ${url.pathname} -> ${status} ${code}: ${err.message}`);
    if (!res.headersSent) sendJson(res, status, { error: code, message: String(err.message || err) });
    else res.end();
  }
});
server.listen(PORT, HOST, () => console.log(`tiksocket-node ouvindo em ${HOST}:${PORT} (legado: ${LEGACY_URL || 'off'})`));
