'use strict';
const fs = require('node:fs');
const path = require('node:path');
const { encryptJson, decryptJson, normalizeCode, chooseSubmitButton, HttpError } = require('./helpers');
const { dialogSnapshot, coveredSnapshot } = require('./dialog');

const HOME = 'https://www.tiktok.com/';
const LOGIN_URL = 'https://www.tiktok.com/login/qrcode';
const ACCOUNT_URL = 'https://www.tiktok.com/passport/web/account/info/?aid=1459&app_name=tiktok_web';
const INBOX_URL = 'https://www.tiktok.com/messages?lang=en';
const VIEWPORT = { width: 1400, height: 1000 };
const LOGIN_TTL_MS = 300_000;
const sleep = ms => new Promise(r => setTimeout(r, ms));

class Account {
  constructor(name, opts) {
    this.name = name; this.opts = opts;
    this.dir = path.join(opts.dataDir, name);
    this.state = 'none'; this.status = ''; this.profile = this.loadProfile();
    this.qr = null; this.prompt = null; this.promptSig = '';
    this.context = null; this.page = null; this.inboxPage = null;
    this.startedAt = 0; this.watchTimer = null; this.pollTimer = null;
    this.seenMessages = new Set(); this.pollPrimed = false;
    this.lock = Promise.resolve();
  }
  emit(event, data) { this.opts.emit(this.name, event, data); }
  serialized(fn) { const run = () => fn(); this.lock = this.lock.then(run, run); return this.lock; }
  stateFile() { return path.join(this.dir, 'state-node.bin'); }
  loadProfile() {
    try { return JSON.parse(fs.readFileSync(path.join(this.dir, 'profile.json'), 'utf8')); } catch { return null; }
  }
  hasSavedSession() { return fs.existsSync(this.stateFile()); }
  loadStorageState() {
    try { return decryptJson(fs.readFileSync(this.stateFile()), this.opts.key); } catch { return undefined; }
  }
  async saveSession() {
    if (!this.context) return;
    fs.mkdirSync(this.dir, { recursive: true });
    const state = await this.context.storageState();
    fs.writeFileSync(this.stateFile(), encryptJson(state, this.opts.key), { mode: 0o600 });
    if (this.profile) fs.writeFileSync(path.join(this.dir, 'profile.json'), JSON.stringify(this.profile));
  }
  async ensureContext(withSaved = true) {
    if (this.context) return this.context;
    const browser = await this.opts.getBrowser();
    this.context = await browser.newContext({
      viewport: VIEWPORT,
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
      timezoneId: this.opts.timezone || 'America/Sao_Paulo',
      storageState: withSaved ? this.loadStorageState() : undefined,
    });
    return this.context;
  }
  pageAlive() { return !!(this.page && !this.page.isClosed()); }
  async fetchProfile() {
    if (!this.context) return null;
    try {
      const res = await this.context.request.get(ACCOUNT_URL, { timeout: 20000 });
      const body = await res.json();
      const d = body && body.data;
      if (!d || !(d.username || d.user_id_str || d.user_id)) return null;
      return { id: String(d.user_id_str || d.user_id || ''), username: String(d.username || ''),
        nickname: String(d.screen_name || ''), avatar: String(d.avatar_url || '') };
    } catch { return null; }
  }
  async hasSessionCookie() {
    if (!this.context) return false;
    try {
      const cookies = await this.context.cookies(HOME);
      return cookies.some(c => ['sessionid','sessionid_ss'].includes(c.name) && c.value);
    } catch { return false; }
  }
  loginView() {
    const view = { state: this.state, status: this.status, profile: this.hasSavedSession() || this.state === 'open' ? this.profile : null };
    if (this.state === 'qr' && this.qr) view.qr = this.qr;
    if (this.state === 'verify' && this.prompt) view.prompt = this.prompt;
    return view;
  }
  async startLogin() {
    return this.serialized(async () => {
      if (this.state === 'verify' && this.pageAlive()) {
        throw new HttpError(409, 'verify_in_progress', 'verificação em andamento: envie o código; pedir QR cancela a verificação');
      }
      if (this.state === 'open' && await this.hasSessionCookie()) return this.loginView();
      await this.closeLoginPage();
      this.state = 'starting'; this.qr = null; this.prompt = null; this.promptSig = ''; this.status = '';
      // Sessão salva válida? Abre direto, sem QR.
      await this.ensureContext(true);
      if (await this.hasSessionCookie()) {
        const profile = await this.fetchProfile();
        if (profile) { this.profile = profile; await this.markOpen(); return this.loginView(); }
      }
      // Login novo: contexto limpo, página única e viva até concluir.
      await this.context.close().catch(() => {}); this.context = null;
      await this.ensureContext(false);
      this.page = await this.context.newPage();
      this.startedAt = Date.now();
      let qrResolve; const qrSeen = new Promise(r => { qrResolve = r; });
      this.page.on('response', async response => {
        const url = response.url();
        try {
          if (url.includes('get_qrcode')) {
            const body = await response.json().catch(() => null);
            const d = body && body.data;
            if (d && (d.qrcode || d.qrcode_index_url)) {
              const image = d.qrcode ? `data:image/png;base64,${String(d.qrcode).split(',').pop()}` : '';
              this.qr = { url: String(d.qrcode_index_url || ''), image };
              qrResolve();
            }
          } else if (url.includes('check_qrconnect')) {
            const body = await response.json().catch(() => null);
            const status = body && body.data && body.data.status;
            if (status && status !== this.status) { this.status = status; this.emit('qr.status', status); }
          }
        } catch {}
      });
      let loaded = false;
      for (let attempt = 0; attempt < 3 && !loaded; attempt++) {
        try { await this.page.goto(LOGIN_URL, { waitUntil: 'domcontentloaded', timeout: 30000 }); loaded = true; }
        catch (e) { console.warn(`[${this.name}] login page failed try ${attempt + 1}: ${e.message}`); await sleep(2000 * (attempt + 1)); }
      }
      if (!loaded) { this.state = 'closed'; throw new HttpError(502, 'unavailable', 'TikTok login page did not load'); }
      await Promise.race([qrSeen, sleep(15000)]);
      if (!this.qr || !this.qr.image) {
        try {
          const canvas = this.page.locator('canvas').first;
          await canvas.waitFor({ state: 'visible', timeout: 10000 });
          const shot = await canvas.screenshot({ timeout: 5000 });
          this.qr = { url: (this.qr && this.qr.url) || '', image: `data:image/png;base64,${shot.toString('base64')}` };
        } catch {
          const shot = await this.page.screenshot({ timeout: 5000 }).catch(() => null);
          if (!shot) { this.state = 'closed'; throw new HttpError(502, 'unavailable', 'TikTok login page did not render'); }
          this.qr = { url: '', image: `data:image/png;base64,${shot.toString('base64')}` };
        }
      }
      this.state = 'qr';
      this.emit('qr', { url: this.qr.url, has_image: !!this.qr.image });
      this.startWatch();
      return this.loginView();
    });
  }
  startWatch() {
    this.stopWatch();
    this.watchTimer = setInterval(() => { this.watchTick().catch(e => console.warn(`[${this.name}] watch: ${e.message}`)); }, 2000);
    if (this.watchTimer.unref) this.watchTimer.unref();
  }
  stopWatch() { if (this.watchTimer) clearInterval(this.watchTimer); this.watchTimer = null; }
  async watchTick() {
    if (!['qr','verify'].includes(this.state)) return;
    if (Date.now() - this.startedAt > LOGIN_TTL_MS) {
      this.state = 'closed'; this.qr = null; this.prompt = null; this.stopWatch();
      this.emit('connection.update', { connection: 'close', reason: 'login_expired' });
      return;
    }
    if (await this.hasSessionCookie()) {
      await sleep(3000);
      this.profile = await this.fetchProfile() || this.profile || { id: '', username: '', nickname: '', avatar: '' };
      await this.markOpen();
      return;
    }
    if (!this.pageAlive()) {
      // Página morreu no meio: estado tratável, nunca reabrir login por
      // cima de uma verificação (era o loop). Usuário pede QR novo.
      this.state = 'closed'; this.qr = null; this.prompt = null; this.stopWatch();
      this.emit('connection.update', { connection: 'close', reason: 'login_page_closed' });
      return;
    }
    let covered = false;
    try { covered = await this.page.evaluate(coveredSnapshot); } catch { covered = false; }
    if (covered) {
      const prompt = await this.readPrompt();
      if (prompt && (prompt.inputs.length || prompt.buttons.length || prompt.lines.length)) {
        const sig = JSON.stringify([prompt.title, prompt.lines, prompt.buttons.map(b => b.label), prompt.inputs.length]);
        this.state = 'verify'; this.qr = null; this.prompt = prompt;
        if (sig !== this.promptSig) { this.promptSig = sig; this.emit('verify', prompt); }
      }
    }
  }
  async readPrompt() {
    if (!this.pageAlive()) return null;
    try {
      const found = await this.page.evaluate(dialogSnapshot) || {};
      const prompt = { title: found.title || '', lines: found.lines || [], buttons: found.buttons || [],
        inputs: found.inputs || [], captcha: !!found.captcha, needs_code: !!found.needs_code,
        has_screenshot: false };
      if (prompt.captcha || !(prompt.buttons.length || prompt.inputs.length || prompt.lines.length)) {
        prompt.has_screenshot = true;
      }
      return prompt;
    } catch { return null; }
  }
  async markOpen() {
    this.state = 'open'; this.qr = null; this.prompt = null; this.stopWatch();
    await this.saveSession();
    this.emit('connection.update', { connection: 'open' });
    this.startDmPoll();
  }
  livePageOrThrow() {
    if (!this.pageAlive()) throw new HttpError(409, 'not_connected', 'no login in progress; request a new QR');
    return this.page;
  }
  async submitCode(rawCode) {
    return this.serialized(async () => {
      const code = normalizeCode(rawCode);
      if (!code) throw new HttpError(400, 'bad_input', 'empty code');
      const page = this.livePageOrThrow(); // nunca goto/reabrir aqui
      await page.evaluate(dialogSnapshot).catch(() => null);
      const boxes = page.locator('[data-ea-input]');
      try { await boxes.first().waitFor({ state: 'visible', timeout: 10000 }); }
      catch { throw new HttpError(409, 'code_field_not_found', 'campo de código não apareceu na página viva; não enviei nada'); }
      const count = await boxes.count();
      if (count > 1) {
        await boxes.first().click({ timeout: 5000 });
        await page.keyboard.type(code, { delay: 90 });
      } else {
        await boxes.first().fill(code, { timeout: 5000 });
      }
      await sleep(400);
      const values = await boxes.evaluateAll(els => els.map(el => el.value || ''));
      if (values.join('').replace(/\s+/g, '') !== code) {
        throw new HttpError(502, 'code_not_typed', `código não entrou no campo (${values.join('').length}/${code.length} dígitos)`);
      }
      const prompt = await this.readPrompt();
      const button = chooseSubmitButton(prompt ? prompt.buttons : []);
      if (button) {
        const locator = page.locator(`[data-ea-btn="${button.i}"]`).first();
        await locator.waitFor({ state: 'visible', timeout: 5000 });
        for (let i = 0; i < 20 && await locator.isDisabled().catch(() => false); i++) await sleep(250);
        if (await locator.isDisabled().catch(() => false)) throw new HttpError(409, 'submit_disabled', 'botão de enviar continua desabilitado');
        await locator.click({ timeout: 5000 });
      } else {
        await page.keyboard.press('Enter');
      }
      this.startedAt = Math.max(this.startedAt, Date.now() - LOGIN_TTL_MS + 180_000);
      await sleep(2500);
      await this.watchTick().catch(() => {});
      return this.loginView();
    });
  }
  async press(index) {
    return this.serialized(async () => {
      const page = this.livePageOrThrow();
      await page.evaluate(dialogSnapshot).catch(() => null);
      await page.locator(`[data-ea-btn="${Number(index) || 0}"]`).first().click({ timeout: 5000 });
      await sleep(1500); await this.watchTick().catch(() => {});
      return this.loginView();
    });
  }
  async tap(x, y, x2, y2) {
    return this.serialized(async () => {
      const page = this.livePageOrThrow();
      const clamp = v => Math.min(1, Math.max(0, Number(v) || 0));
      if (x2 !== undefined && x2 !== null) {
        await page.mouse.move(clamp(x) * VIEWPORT.width, clamp(y) * VIEWPORT.height);
        await page.mouse.down();
        await page.mouse.move(clamp(x2) * VIEWPORT.width, clamp(y2) * VIEWPORT.height, { steps: 18 });
        await page.mouse.up();
      } else {
        await page.mouse.click(clamp(x) * VIEWPORT.width, clamp(y) * VIEWPORT.height);
      }
      await sleep(1200);
      const prompt = await this.readPrompt();
      return { prompt: prompt || {}, screenshot: '' };
    });
  }
  async screenshot() {
    const page = this.livePageOrThrow();
    try { return await page.screenshot({ type: 'jpeg', quality: 70, timeout: 3000 }); } catch { throw new HttpError(404, 'screenshot_unavailable', 'screenshot indisponível nesta etapa'); }
  }
  async closeLoginPage() {
    this.stopWatch();
    if (this.page && !this.page.isClosed()) await this.page.close().catch(() => {});
    this.page = null;
  }
  // ---- DM: mesma sessão/contexto, página de mensagens ----
  async ensureInboxPage() {
    await this.ensureContext(true);
    if (!this.inboxPage || this.inboxPage.isClosed()) {
      this.inboxPage = await this.context.newPage();
      await this.inboxPage.goto(INBOX_URL, { waitUntil: 'domcontentloaded', timeout: 60000 });
      await sleep(3000);
    }
    return this.inboxPage;
  }
  async chats() {
    if (!(await this.hasSessionCookie()) && !this.hasSavedSession()) throw new HttpError(409, 'not_connected', 'log in first');
    const page = await this.ensureInboxPage();
    const rows = await page.evaluate(() => [...document.querySelectorAll('[data-e2e="dm-new-conversation-item"], [data-conv-id]')].map(e => ({
      id: e.dataset.convId || (e.querySelector('[data-conv-id]') || {}).dataset?.convId || '',
      name: (e.querySelector('[data-e2e="dm-new-conversation-nickname"]') || {}).innerText || '',
      unread: !!e.querySelector('[class*="Unread"], [class*="unread"], [class*="Badge"], [class*="badge"]'),
      avatar: ((e.querySelector('[data-e2e="dm-new-conversation-avatar"] img') || {}).src) || '',
    })));
    return rows.filter(r => r.id);
  }
  async openChat(chatId) {
    const page = await this.ensureInboxPage();
    const item = page.locator(`[data-conv-id="${String(chatId).replace(/"/g, '')}"]`).first();
    await item.click({ timeout: 10000 });
    await sleep(1500);
    return page;
  }
  async messages(chatId) {
    const page = await this.openChat(chatId);
    return page.evaluate(chatIdArg => {
      const list = document.querySelector('[data-e2e="dm-new-message-list"]') || document;
      return [...list.querySelectorAll('[data-e2e="dm-new-chat-item"]')].map(el => {
        const wrap = el.closest('[data-index]');
        const link = el.querySelector('a[href^="/@"]');
        const more = el.querySelector('[id^="more-action-icon-msg-"]');
        const imgs = [...el.querySelectorAll('img')].map(i => i.src).filter(s => s && !s.includes('-avt-'));
        return { id: more ? more.id.replace('more-action-icon-msg-', '') : (wrap ? wrap.dataset.index : ''),
          chat_id: chatIdArg, from_me: !link, kind: imgs.length ? 'image' : 'text',
          text: (el.innerText || '').trim().slice(0, 4000), image: imgs[0] || '' };
      }).filter(m => m.id);
    }, String(chatId));
  }
  async sendMessage(chatId, text) {
    return this.serialized(async () => {
      const page = await this.openChat(chatId);
      const box = page.locator('[data-e2e="dm-new-chatbox"] [contenteditable="true"], [data-e2e="dm-new-chatbox"] textarea, [data-e2e="dm-new-chatbox"] input').first();
      await box.click({ timeout: 10000 });
      await page.keyboard.type(String(text || ''), { delay: 15 });
      await page.keyboard.press('Enter');
      await sleep(1500);
      await this.saveSession().catch(() => {});
      return { ok: true, id: '', chat_id: String(chatId) };
    });
  }
  startDmPoll() {
    if (this.pollTimer) return;
    const interval = Number(this.opts.dmPollSeconds || 25) * 1000;
    this.pollTimer = setInterval(() => { this.dmPollTick().catch(e => console.warn(`[${this.name}] dm poll: ${e.message}`)); }, interval);
    if (this.pollTimer.unref) this.pollTimer.unref();
  }
  async dmPollTick() {
    if (this.state !== 'open') return;
    const chats = await this.chats().catch(() => []);
    for (const chat of chats.filter(c => c.unread)) {
      const messages = await this.messages(chat.id).catch(() => []);
      const fresh = messages.filter(m => !m.from_me && !this.seenMessages.has(m.id));
      messages.forEach(m => this.seenMessages.add(m.id));
      if (this.pollPrimed && fresh.length) {
        this.emit('messages.upsert', { chat: { id: chat.id, name: chat.name, avatar: chat.avatar }, messages: fresh });
      }
    }
    this.pollPrimed = true;
  }
  async me() {
    if (this.state === 'open' || this.hasSavedSession()) {
      await this.ensureContext(true).catch(() => {});
      const profile = await this.fetchProfile();
      if (profile) { this.profile = profile; if (this.state !== 'open') await this.markOpen(); }
    }
    return this.profile && (this.state === 'open' || this.hasSavedSession())
      ? { connected: true, profile: this.profile } : { connected: false };
  }
  async logout() {
    this.stopWatch(); if (this.pollTimer) clearInterval(this.pollTimer); this.pollTimer = null;
    await this.closeLoginPage();
    if (this.inboxPage && !this.inboxPage.isClosed()) await this.inboxPage.close().catch(() => {});
    this.inboxPage = null;
    if (this.context) await this.context.close().catch(() => {});
    this.context = null; this.state = 'closed'; this.profile = null;
    fs.rmSync(this.stateFile(), { force: true });
    fs.rmSync(path.join(this.dir, 'profile.json'), { force: true });
    this.emit('connection.update', { connection: 'close', reason: 'logout' });
    return { ok: true };
  }
}
module.exports = { Account };
