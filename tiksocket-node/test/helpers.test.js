'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { normalizeCode, chooseSubmitButton, accountNameOk, encryptJson, decryptJson } = require('../src/helpers');

test('normalizeCode remove espaços', () => assert.equal(normalizeCode(' 12 34 56 '), '123456'));
test('botão de enviar nunca é Resend', () => {
  const button = chooseSubmitButton([
    { i: 0, label: 'Resend code' }, { i: 1, label: 'Next' }, { i: 2, label: 'Cancel' }]);
  assert.equal(button.i, 1);
});
test('botão desabilitado é ignorado', () => {
  assert.equal(chooseSubmitButton([{ i: 0, label: 'Verify', disabled: true }]), null);
});
test('nome de conta validado', () => {
  assert.equal(accountNameOk('gleicylene'), true);
  assert.equal(accountNameOk('../etc'), false);
});
test('sessão criptografada ida e volta', () => {
  const key = Buffer.alloc(32, 7).toString('base64url');
  const blob = encryptJson({ cookies: [{ name: 'sessionid', value: 'x' }] }, key);
  assert.deepEqual(decryptJson(blob, key), { cookies: [{ name: 'sessionid', value: 'x' }] });
  assert.equal(blob.includes(Buffer.from('sessionid')), false);
});
