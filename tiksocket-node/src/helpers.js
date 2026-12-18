'use strict';
const crypto = require('node:crypto');

const SUBMIT_LABELS = ['next','verify','confirm','submit','continue','ok','log in','avançar','verificar','confirmar','enviar','continuar','entrar'];
const RESEND = /resend|reenviar|send again|enviar novamente/i;

function normalizeCode(code) { return String(code || '').replace(/\s+/g, '').slice(0, 12); }
function isResendLabel(label) { return RESEND.test(String(label || '')); }
function chooseSubmitButton(buttons) {
  const usable = (buttons || []).filter(b => b && !b.disabled && !isResendLabel(b.label));
  for (const wanted of SUBMIT_LABELS) {
    const exact = usable.find(b => String(b.label || '').trim().toLowerCase() === wanted);
    if (exact) return exact;
  }
  return usable.find(b => SUBMIT_LABELS.some(w => String(b.label || '').toLowerCase().includes(w))) || null;
}
function accountNameOk(name) { return /^[A-Za-z0-9_.-]{1,40}$/.test(String(name || '')); }
function deriveKey(raw) {
  const text = String(raw || '');
  try {
    const decoded = Buffer.from(text.replace(/-/g, '+').replace(/_/g, '/'), 'base64');
    if (decoded.length === 32) return decoded;
  } catch {}
  return crypto.createHash('sha256').update(text || 'tiksocket-node-dev-key').digest();
}
function encryptJson(value, rawKey) {
  const iv = crypto.randomBytes(12);
  const cipher = crypto.createCipheriv('aes-256-gcm', deriveKey(rawKey), iv);
  const body = Buffer.concat([cipher.update(JSON.stringify(value), 'utf8'), cipher.final()]);
  return Buffer.concat([iv, cipher.getAuthTag(), body]);
}
function decryptJson(buffer, rawKey) {
  const iv = buffer.subarray(0, 12), tag = buffer.subarray(12, 28), body = buffer.subarray(28);
  const decipher = crypto.createDecipheriv('aes-256-gcm', deriveKey(rawKey), iv);
  decipher.setAuthTag(tag);
  return JSON.parse(Buffer.concat([decipher.update(body), decipher.final()]).toString('utf8'));
}
class HttpError extends Error {
  constructor(status, code, message) { super(message || code); this.status = status; this.code = code; }
}
module.exports = { normalizeCode, isResendLabel, chooseSubmitButton, accountNameOk, encryptJson, decryptJson, HttpError };
