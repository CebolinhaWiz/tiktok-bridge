"""Painel visual da ponte (HTML servido pela ponte, sem framework).

Login pelo token de status uma vez: o token nunca vai na URL nem no
cookie — o cookie guarda só um HMAC dele (sessão). Telas: contas
(card por conta), conta aberta (QR/código, URL por conta para copiar,
eventos), eventos e chaves de API. Não toca no fluxo de DM: lê estado
e chama as mesmas ações de login que a página de status já chamava.
"""

import hashlib
import hmac
import html
import secrets
from urllib.parse import quote

COOKIE_NAME = "ponte_painel"
SCOPES = [
    "accounts:read", "accounts:write", "connections:read",
    "connections:write", "messages:send", "events:read", "admin",
]


def _esc(value):
    return html.escape(str(value if value is not None else ""))


def session_cookie_value(token):
    """Valor do cookie: HMAC do token, nunca o token em si."""
    return hmac.new(token.encode(), b"ponte-painel-sessao",
                    hashlib.sha256).hexdigest()


def cookie_header(token, secure=False):
    parts = [f"{COOKIE_NAME}={session_cookie_value(token)}",
             "Path=/", "HttpOnly", "SameSite=Lax", "Max-Age=2592000"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def clear_cookie_header(secure=False):
    parts = [f"{COOKIE_NAME}=", "Path=/", "HttpOnly", "SameSite=Lax",
             "Max-Age=0"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def session_ok(token, cookie_header_value):
    if not token or not cookie_header_value:
        return False
    for part in cookie_header_value.split(";"):
        name, _, value = part.strip().partition("=")
        if name == COOKIE_NAME and value:
            return hmac.compare_digest(value, session_cookie_value(token))
    return False


def mask_identifier(identifier):
    identifier = str(identifier or "")
    if len(identifier) <= 8:
        return identifier
    return f"{identifier[:4]}...{identifier[-3:]}"


def new_api_key():
    return "tbk_" + secrets.token_urlsafe(32)


def hash_api_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 0;
  background: #000; color: #f5f5f7; line-height: 1.5; }
main { max-width: 760px; margin: 0 auto; padding: 20px 16px 40px; }
h1 { font-size: 1.4rem; margin: 0 0 4px; letter-spacing: -0.01em; }
h2 { font-size: 1.05rem; margin: 0 0 12px; }
p { margin: 8px 0; color: #d6d6dc; }
strong { color: #fff; }
nav { display: flex; gap: 8px; flex-wrap: wrap; margin: 14px 0 18px; }
nav a, nav button { min-height: 44px; display: inline-flex; align-items: center;
  padding: 10px 16px; background: #1a1a21; border: 1px solid #2e2e38;
  border-radius: 12px; color: #fff; text-decoration: none; font-weight: 600; }
.card { background: #101014; border: 1px solid #23232b; border-radius: 16px;
  padding: 16px; margin: 0 0 14px; }
button, input, select { font-size: 1rem; min-height: 44px; padding: 10px 14px;
  margin: 4px 4px 4px 0; border-radius: 12px; }
button { background: #0356c5; color: #fff; border: 0; font-weight: 600;
  cursor: pointer; }
button:active { background: #02479f; }
button.secundario { background: #1a1a21; border: 1px solid #2e2e38; }
input, select { background: #1a1a21; color: #fff; border: 1px solid #2e2e38;
  max-width: 100%; }
input:focus, select:focus { outline: 2px solid #0356c5; outline-offset: 1px; }
input[readonly] { width: 100%; }
label { color: #d6d6dc; display: block; margin: 8px 0; }
label.inline { display: inline-flex; align-items: center; gap: 6px;
  margin-right: 12px; }
ul { padding-left: 1.2em; margin: 8px 0; color: #d6d6dc; }
li { margin: 4px 0; overflow-wrap: anywhere; }
img.qr { width: 100%; max-width: 320px; display: block; background: #fff;
  padding: 12px; border-radius: 16px; margin: 12px 0; }
.estado { font-weight: 700; color: #fff; }
.aviso { color: #fbbf24; }
.erro { color: #f87171; }
.log { list-style: none; padding: 0; margin: 0; font-size: 0.9rem; }
.log li { padding: 8px 0; border-top: 1px solid #23232b; margin: 0; }
.log li:first-child { border-top: 0; }
code { overflow-wrap: anywhere; }
a { color: #7db4ff; }
@media (max-width: 480px) { main { padding: 16px 12px 32px; }
  button { width: 100%; margin-right: 0; } nav button { width: auto; } }
"""


AUTO_REFRESH_JS = """
<script>
setInterval(function () {
  if (document.hidden) return;
  var el = document.activeElement;
  if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' ||
             el.tagName === 'SELECT')) return;
  var code = document.querySelector('input[name="code"]');
  if (code && code.value) return;
  location.reload();
}, 4000);
</script>
"""


def _page(title, body, nav=True, auto_refresh=False):
    nav_html = ""
    if nav:
        nav_html = (
            '<nav><a href="/painel">Contas</a>'
            '<a href="/painel/eventos">Eventos</a>'
            '<a href="/painel/chaves">Chaves de API</a>'
            '<form method="post" action="/painel/sair" style="margin:0">'
            '<button type="submit" class="secundario">Sair</button>'
            "</form></nav>")
    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>{_esc(title)} — Ponte TikTok</title>
<style>{_CSS}</style>
</head>
<body>
<main>
<h1>Ponte TikTok</h1>
{nav_html}
{body}
</main>
{AUTO_REFRESH_JS if auto_refresh else ""}
</body>
</html>"""


def render_login(error=""):
    error_html = f'<p class="erro">{_esc(error)}</p>' if error else ""
    body = f"""
<section class="card">
<h2>Entrar</h2>
<p>Digite o token da ponte uma vez. Ele fica na sessão do navegador,
nunca na URL.</p>
{error_html}
<form method="post" action="/painel/login">
<label>Token <input name="token" type="password" autocomplete="current-password"
 required></label>
<button type="submit">Entrar</button>
</form>
</section>"""
    return _page("Entrar", body, nav=False)


def _state_label(account):
    state = str(account.get("login_state") or account.get("status") or "")
    if state in ("open", "aberto", "connected", "confirmado", "confirmed"):
        return "conectado"
    if state in ("qr",):
        return "aguardando QR"
    if state in ("verify", "verificacao"):
        return "aguardando verificação"
    if account.get("username"):
        return "conectado"
    return "sem login"


def render_accounts(accounts, error="", notice=""):
    cards = ""
    for account in accounts:
        session = account.get("session_name") or ""
        username = account.get("username") or ""
        inbox = account.get("inbox_label") or ""
        if inbox:
            inbox_html = f"<p>Caixa do Chatwoot: <strong>{_esc(inbox)}</strong></p>"
        else:
            inbox_html = "<p><strong>nenhuma caixa cadastrada ainda</strong></p>"
        warning = ""
        if account.get("comments_502"):
            warning = ('<p class="aviso">Comentários retornando 502 do '
                       "TikTok (a DM é outro caminho).</p>")
        cards += f"""
<section class="card">
<h2>{_esc(session)}{f" — @{_esc(username)}" if username else ""}</h2>
<p>TikTok: <span class="estado">{_esc(_state_label(account))}</span></p>
{inbox_html}
{warning}
<p><a href="/painel/contas/{int(account['id'])}">Abrir conta</a></p>
</section>"""
    error_html = f'<p class="erro">{_esc(error)}</p>' if error else ""
    notice_html = f"<p><strong>{_esc(notice)}</strong></p>" if notice else ""
    body = f"""
{error_html}{notice_html}
{cards or '<section class="card"><p>Nenhuma conta ainda.</p></section>'}
<section class="card">
<h2>Nova conta</h2>
<form method="post" action="/painel/contas">
<label>Nome da sessão <input name="session_name" required
 pattern="[\\w.-]+" placeholder="ex.: gleicylene"></label>
<button type="submit">Criar conta</button>
</form>
</section>"""
    return _page("Contas", body)


def _events_html(events):
    if not events:
        return "<p>Nenhum evento ainda.</p>"
    items = ""
    for event in events:
        items += (f"<li>{_esc(event.get('created_at') or '')} — "
                  f"<strong>{_esc(event.get('type') or '')}</strong> "
                  f"({_esc(event.get('status') or '')})</li>")
    return f'<ul class="log">{items}</ul>'


def render_account(account, view, events, account_url, error="",
                   notice=""):
    session = account.get("session_name") or ""
    base_path = "/conta/" + quote(session, safe="")
    state = str((view or {}).get("state") or "")
    merged = dict(account)
    if state:
        merged["login_state"] = state
    qr = (view or {}).get("qr") or {}
    prompt = (view or {}).get("prompt") or {}
    # Um estado, um caminho: em verify, mostrar QR/"Pedir QR" convida a
    # cancelar a verificação em andamento; em qr, campo de código só
    # confunde. Conectado não mostra formulário de login.
    if state in ("verify", "verificacao"):
        login_html = f"""
<form method="post" action="{base_path}/login/email">
<button type="submit" class="secundario">Enviar código por email</button></form>
<form method="post" action="{base_path}/login/code">
<label>Código recebido <input name="code" inputmode="numeric"
 autocomplete="one-time-code"></label>
<button type="submit">Enviar código</button></form>
<p><a href="{base_path}/">Página de status desta conta</a> (QR,
verificação e contadores)</p>"""
    elif state in ("open", "aberto", "connected", "confirmado",
                   "confirmed"):
        login_html = f"""
<p><a href="{base_path}/">Página de status desta conta</a> (QR,
verificação e contadores)</p>"""
    else:
        qr_html = ""
        if qr.get("image"):
            qr_html = (f'<img src="{_esc(qr["image"])}" alt="QR de login '
                       'do TikTok" class="qr">')
        login_html = f"""
{qr_html}
<form method="post" action="{base_path}/login/qr">
<button type="submit">Pedir QR</button></form>
<p><a href="{base_path}/">Página de status desta conta</a> (QR,
verificação e contadores)</p>"""
    if prompt.get("title"):
        login_html = (f"<p><strong>{_esc(prompt['title'])}</strong></p>"
                      + login_html)
    inbox = account.get("inbox_label") or ""
    inbox_html = (f"<p>Caixa do Chatwoot: <strong>{_esc(inbox)}</strong></p>"
                  if inbox else
                  "<p><strong>nenhuma caixa cadastrada ainda</strong></p>")
    error_html = f'<p class="erro">{_esc(error)}</p>' if error else ""
    notice_html = f"<p><strong>{_esc(notice)}</strong></p>" if notice else ""
    body = f"""
{error_html}{notice_html}
<section class="card">
<h2>{_esc(session)}</h2>
<p>TikTok: <span class="estado">{_esc(_state_label(merged))}</span></p>
{inbox_html}
{login_html}
</section>
<section class="card">
<h2>Conexão</h2>
<p>URL desta conta para colocar na caixa TikTok Lite do Chatwoot:</p>
<input readonly value="{_esc(account_url)}" onclick="this.select()">
</section>
<section class="card">
<h2>Eventos recentes</h2>
{_events_html(events)}
</section>"""
    connected = _state_label(merged) == "conectado"
    return _page(session or "Conta", body, auto_refresh=not connected)


def render_events(events):
    body = f"""
<section class="card">
<h2>Eventos</h2>
{_events_html(events)}
</section>"""
    return _page("Eventos", body)


def render_keys(keys, created_key="", error=""):
    created_html = ""
    if created_key:
        created_html = f"""
<section class="card">
<h2>Chave criada</h2>
<p>Guarde agora: ela não é mostrada de novo.</p>
<input readonly value="{_esc(created_key)}" onclick="this.select()">
</section>"""
    items = ""
    for key in keys:
        revoked = key.get("revoked_at")
        status = "revogada" if revoked else "ativa"
        revoke = ""
        if not revoked:
            revoke = (f'<form method="post" '
                      f'action="/painel/chaves/{int(key["id"])}/revogar" '
                      f'style="display:inline">'
                      f'<button type="submit" class="secundario">Revogar'
                      f"</button></form>")
        items += (f"<li><strong>{_esc(key.get('name') or '(sem nome)')}"
                  f"</strong> — {_esc(', '.join(key.get('scopes') or []))}"
                  f" — {status} — último uso: "
                  f"{_esc(key.get('last_used_at') or 'nunca')} {revoke}</li>")
    scopes_html = "".join(
        f'<label class="inline"><input type="checkbox" name="scopes" '
        f'value="{scope}"> {scope}</label>' for scope in SCOPES)
    error_html = f'<p class="erro">{_esc(error)}</p>' if error else ""
    body = f"""
{error_html}{created_html}
<section class="card">
<h2>Chaves de API</h2>
<ul class="log">{items or '<li>Nenhuma chave ainda.</li>'}</ul>
</section>
<section class="card">
<h2>Nova chave</h2>
<form method="post" action="/painel/chaves">
<label>Nome <input name="name" placeholder="ex.: integracao"></label>
<p>Escopos:</p>
<p>{scopes_html}</p>
<button type="submit">Criar chave</button>
</form>
</section>"""
    return _page("Chaves de API", body)
