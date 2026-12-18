"""Servidor HTTP da ponte (só stdlib).

Rotas:
- GET  /health            -> {"status": "ok"} (para o healthcheck do Docker)
- GET  /                  -> página de status (QR, verificação, contadores, log)
- GET  /login             -> estado do login em JSON (para o Chatwoot)
- GET  /login/screenshot  -> foto do quebra-cabeça (via TikSocket)
- POST /login/email       -> toca na opção "Email" e pede o código por email
- POST /login/code        -> envia o código de verificação ao TikTok
- POST /login/tap         -> arrasta no quebra-cabeça (coordenadas 0 a 1)
- POST /login/press       -> clica um botão do TikTok pelo número
  (Email, Next... — sem coordenadas, não erra quando o modal muda de lugar)
- POST /login/qr          -> pede um QR novo
- POST /webhook/chatwoot  -> recebe message_created do Chatwoot
- POST /register-inbox    -> cadastro automático da caixa TikTok Lite
  (o Chatwoot entrega identifier e secret ao criar a caixa)
- /conta/<session_name>/... -> as mesmas rotas de status/login/cadastro
  (e webhook) roteadas para a conta daquela sessão; é a URL que a
  segunda pessoa coloca na caixa TikTok Lite dela, com o mesmo token.
  Sem prefixo, tudo continua na conta padrão. Sessão inexistente no
  prefixo (ou indicada no cadastro) dá 404 account_not_found — nunca
  cai na conta padrão em silêncio.
- /api/v1/*               -> REST API (app/api.py, Bearer API key)
- /painel                 -> painel visual (app/panel.py): login pelo
  token uma vez (cookie de sessão, token fora da URL), contas, conta
  aberta (QR/URL/eventos), eventos e chaves de API

O webhook é autenticado pela assinatura HMAC do Chatwoot:
  X-Chatwoot-Signature: sha256=<HMAC-SHA256(secret, "<timestamp>.<corpo>")>
  X-Chatwoot-Timestamp: <unix>
com tolerância de 5 minutos para o relógio. Sem assinatura válida, 401.

A página de status é protegida por token quando BRIDGE_STATUS_TOKEN está
definido (?token= ou Authorization: Bearer).
"""

import hashlib
import hmac
import html
import json
import re
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

from .api import Api
from . import panel

_SIGNATURE_TOLERANCE_SECONDS = 300

# Ações de login: só POST. Um GET aqui (refresh depois de um clique,
# link colado, pré-visualização) não pode cair no 404 genérico nem
# parecer a página de fallback do proxy — responde 405 claro.
_LOGIN_ACTION_PATHS = (
    "/login/code", "/login/tap", "/login/press", "/login/qr",
    "/login/email",
)

# Quanto o POST de formulário espera a ação antes de redirecionar.
# A ação pode encadear pedidos ao TikSocket com timeout de 30 s cada
# (ex.: tap_email_option faz login_state + press/tap); segurar a
# resposta do formulário até o fim estoura o timeout do proxy do
# EasyPanel sob CPU saturada e o navegador fica na URL da ação vendo
# "Service is not reachable". Esperar só um pouco mantém o erro
# rápido como 502 na hora; o que demorar continua em segundo plano e
# o formulário já redireciona para a página de status.
_FORM_LOGIN_WAIT_SECONDS = 2.5


def verify_signature(secret, timestamp_header, signature_header, body):
    """Confere a assinatura HMAC que o Chatwoot manda no webhook."""
    if not timestamp_header or not signature_header:
        return False
    try:
        timestamp = int(timestamp_header)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - timestamp) > _SIGNATURE_TOLERANCE_SECONDS:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"),
        f"{timestamp}.".encode("utf-8") + body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _esc(value):
    return html.escape(str(value if value is not None else ""))


def split_account_prefix(path):
    """'/conta/gleicylene/login' -> ('gleicylene', '/login').

    Sem prefixo devolve (None, path). '/conta/<sessão>' e
    '/conta/<sessão>/' são a página de status daquela conta.
    """
    parts = path.split("/")
    if len(parts) >= 3 and parts[1] == "conta" and parts[2]:
        rest = "/" + "/".join(parts[3:])
        return unquote(parts[2]), rest
    return None, path


class BridgeHTTPServer:
    def __init__(self, config, service, manager=None):
        self.config = config
        self.service = service
        self.manager = manager

    def build_server(self):
        config = self.config
        service = self.service
        manager = self.manager
        api = Api(config, service, manager)

        def worker_for(account_id):
            """Worker da conta pedida (?account_id=), senão o padrão."""
            if manager and account_id:
                try:
                    worker = manager.get_worker(int(account_id))
                except (TypeError, ValueError):
                    worker = None
                if worker:
                    return worker
            return service

        def worker_for_session(session_name):
            """(worker, account, erro) da sessão do prefixo /conta/.

            Estrito: sessão inexistente é erro, nunca a conta padrão.
            Conta existe mas sem vaga de worker: account_limit_reached.
            """
            if manager:
                account = manager.store.get_account_by_session(session_name)
                if account is None:
                    return None, None, "account_not_found"
                worker = manager.get_worker(account["id"])
                if worker is None:
                    manager.sync()
                    worker = manager.get_worker(account["id"])
                if worker is None:
                    return None, account, "account_limit_reached"
                return worker, account, None
            # Sem manager (conta única): só a sessão padrão existe.
            default = service.store.get_account(service.account_id)
            if default and default["session_name"] == session_name:
                return service, default, None
            return None, None, "account_not_found"

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # noqa: D102 - silencia o log padrão
                pass

            # -- helpers -------------------------------------------------

            def _send(self, status, body, content_type="text/html; charset=utf-8",
                      headers=None):
                if isinstance(body, str):
                    body = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, status, payload, headers=None):
                self._send(status, json.dumps(payload), "application/json",
                           headers=headers)

            def _redirect(self, location, headers=None):
                self.send_response(303)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()

            def _read_body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _status_token_ok(self):
                token = self.config_status_token
                if not token:
                    return True
                query = parse_qs(urlparse(self.path).query)
                given = (query.get("token") or [""])[0]
                auth = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
                if given and hmac.compare_digest(given, token):
                    return True
                if auth and hmac.compare_digest(auth, token):
                    return True
                # Sessão do painel: cookie com HMAC do token, sem token
                # na URL (o link da conta pode ir sem segredo).
                return panel.session_ok(token, self.headers.get("Cookie", ""))

            def _token_suffix(self, account_id=None):
                parts = []
                # Com sessão do painel (cookie), os forms não carregam
                # mais o token na URL.
                if self.config_status_token and not panel.session_ok(
                        self.config_status_token,
                        self.headers.get("Cookie", "")):
                    parts.append(f"token={self.config_status_token}")
                if account_id:
                    parts.append(f"account_id={account_id}")
                return ("?" + "&".join(parts)) if parts else ""

            def _account_id_param(self):
                query = parse_qs(urlparse(self.path).query)
                return (query.get("account_id") or [None])[0]

            def _base_path(self, session_name):
                if not session_name:
                    return ""
                return "/conta/" + quote(session_name, safe="")

            def _resolve_worker(self, session_name):
                """Worker da rota: prefixo /conta/<sessão> manda; sem
                prefixo vale ?account_id= (legado) e a padrão. Sessão
                do prefixo inexistente/sem vaga responde erro claro e
                devolve None — nunca cai na padrão em silêncio."""
                if not session_name:
                    return worker_for(self._account_id_param())
                worker, _account, error = worker_for_session(session_name)
                if error == "account_not_found":
                    self._send_json(404, {
                        "error": "account_not_found",
                        "session_name": session_name,
                        "message": "Nenhuma conta com essa sessão. "
                                   "Confira a URL /conta/<sessão>."})
                    return None
                if error:
                    self._send_json(409, {"error": error,
                                          "session_name": session_name})
                    return None
                return worker

            # -- rotas ---------------------------------------------------

            def _handle_api(self, method):
                parsed = urlparse(self.path)
                body = self._read_body() if method in ("POST", "PUT", "PATCH") else b""
                status, payload = api.handle(
                    method, parsed.path, parse_qs(parsed.query),
                    self.headers, body)
                self._send_json(status, payload)

            def do_GET(self):
                parsed = urlparse(self.path)
                if parsed.path.startswith("/api/v1"):
                    self._handle_api("GET")
                    return
                if parsed.path == "/painel" or parsed.path.startswith("/painel/"):
                    self._handle_panel_get(parsed.path)
                    return
                session_name, path = split_account_prefix(parsed.path)
                if path in _LOGIN_ACTION_PATHS:
                    self._send_json(405, {
                        "error": "method_not_allowed",
                        "message": "Ação de login só aceita POST; "
                                   "volte para a página de status e "
                                   "use o botão de lá."},
                        headers={"Allow": "POST"})
                    return
                if path == "/health" and not session_name:
                    self._send_json(200, {"status": "ok"})
                    return
                if path == "/login":
                    self._handle_login_state(session_name)
                    return
                if path == "/login/screenshot":
                    self._handle_screenshot(session_name)
                    return
                if path == "/":
                    self._handle_status_page(session_name)
                    return
                self._send_json(404, {"error": "not_found"})

            def do_PUT(self):
                self._handle_api("PUT")

            def do_PATCH(self):
                self._handle_api("PATCH")

            def do_DELETE(self):
                self._handle_api("DELETE")

            def do_POST(self):
                parsed = urlparse(self.path)
                if parsed.path.startswith("/api/v1"):
                    self._handle_api("POST")
                    return
                if parsed.path == "/painel" or parsed.path.startswith("/painel/"):
                    self._handle_panel_post(parsed.path)
                    return
                session_name, path = split_account_prefix(parsed.path)
                if path == "/webhook/chatwoot":
                    self._handle_webhook(session_name)
                    return
                if path == "/register-inbox":
                    self._handle_register_inbox(session_name)
                    return
                if path in _LOGIN_ACTION_PATHS:
                    self._handle_login_action(path, session_name)
                    return
                self._send_json(404, {"error": "not_found"})

            # -- painel visual -------------------------------------------

            def _panel_secure(self):
                return (self.headers.get("X-Forwarded-Proto", "")
                        .split(",")[0].strip() == "https")

            def _panel_authed(self):
                return panel.session_ok(
                    self.config_status_token,
                    self.headers.get("Cookie", ""))

            def _panel_guard(self):
                """True se pode seguir; senão já respondeu (login)."""
                if not self.config_status_token:
                    self._send(503, panel.render_login(
                        "BRIDGE_STATUS_TOKEN não configurado nesta ponte; "
                        "o painel fica fechado sem ele."))
                    return False
                if not self._panel_authed():
                    self._send(401, panel.render_login())
                    return False
                return True

            def _panel_account_data(self, account):
                data = dict(account)
                store = service.store
                connections = store.list_connections(account["id"])
                connection = next(
                    (c for c in connections if c.get("active")),
                    connections[0] if connections else None)
                worker = None
                if manager:
                    worker = manager.get_worker(account["id"])
                elif account["id"] == store.default_account_id:
                    worker = service
                identifier = ""
                if worker is not None:
                    identifier = worker.effective_inbox_identifier()
                elif connection:
                    raw = store.get_connection_raw(connection["id"]) or {}
                    if raw.get("tiktok_account_id") == account["id"]:
                        identifier = raw.get("inbox_identifier") or ""
                inbox_name = (connection or {}).get("inbox_name") or ""
                if identifier:
                    masked = panel.mask_identifier(identifier)
                    data["inbox_label"] = (
                        f"{inbox_name} ({masked})" if inbox_name else masked)
                else:
                    data["inbox_label"] = ""
                data["comments_502"] = bool(worker) and any(
                    "502" in line and "coment" in line.lower()
                    for line in worker.recent_lines)
                data["_worker"] = worker
                return data

            def _panel_accounts(self):
                return [self._panel_account_data(a)
                        for a in service.store.list_accounts()]

            def _handle_panel_get(self, path):
                if not self._panel_guard():
                    return
                if path in ("/painel", "/painel/"):
                    self._send(200, panel.render_accounts(
                        self._panel_accounts()))
                    return
                if path == "/painel/eventos":
                    self._send(200, panel.render_events(
                        service.store.list_events(limit=50)))
                    return
                if path == "/painel/chaves":
                    self._send(200, panel.render_keys(
                        service.store.list_api_keys()))
                    return
                match = re.fullmatch(r"/painel/contas/(\d+)", path)
                if match:
                    account = service.store.get_account(int(match.group(1)))
                    if not account:
                        self._send(404, panel.render_accounts(
                            self._panel_accounts(),
                            error="Conta não encontrada."))
                        return
                    data = self._panel_account_data(account)
                    worker = data.pop("_worker", None)
                    view = {}
                    if worker is not None:
                        try:
                            view = worker.login_display() or {}
                        except Exception as exc:  # noqa: BLE001
                            view = {"error": str(exc)}
                    scheme = ("https" if self._panel_secure() else "http")
                    host = self.headers.get("Host", "")
                    account_url = (
                        f"{scheme}://{host}/conta/"
                        f"{quote(account['session_name'], safe='')}")
                    self._send(200, panel.render_account(
                        data, view,
                        service.store.list_events(
                            account_id=account["id"], limit=20),
                        account_url))
                    return
                self._send_json(404, {"error": "not_found"})

            def _handle_panel_post(self, path):
                body = self._read_body()
                form = parse_qs(body.decode("utf-8", "replace"))
                if path == "/painel/login":
                    token = self.config_status_token
                    given = (form.get("token") or [""])[0]
                    if not token:
                        self._send(503, panel.render_login(
                            "BRIDGE_STATUS_TOKEN não configurado nesta "
                            "ponte; o painel fica fechado sem ele."))
                        return
                    if not given or not hmac.compare_digest(given, token):
                        self._send(401, panel.render_login(
                            "Token não confere."))
                        return
                    self._redirect("/painel", headers={
                        "Set-Cookie": panel.cookie_header(
                            token, secure=self._panel_secure())})
                    return
                if not self._panel_guard():
                    return
                if path == "/painel/sair":
                    self._redirect("/painel", headers={
                        "Set-Cookie": panel.clear_cookie_header(
                            secure=self._panel_secure())})
                    return
                if path == "/painel/contas":
                    session = (form.get("session_name") or [""])[0].strip()
                    if not session or not re.fullmatch(r"[\w.-]+", session):
                        self._send(400, panel.render_accounts(
                            self._panel_accounts(),
                            error="Nome de sessão inválido (letras, "
                                  "números, ponto, hífen e underline)."))
                        return
                    try:
                        account = service.store.create_account({
                            "name": "", "username": "",
                            "session_name": session, "proxy_url": ""})
                    except sqlite3.IntegrityError:
                        self._send(409, panel.render_accounts(
                            self._panel_accounts(),
                            error="Já existe uma conta com essa sessão."))
                        return
                    service.store.audit("painel", "account.created",
                                        "tiktok_account", account["id"])
                    if manager:
                        manager.sync()
                    self._redirect(f"/painel/contas/{account['id']}")
                    return
                if path == "/painel/chaves":
                    scopes = [s for s in form.get("scopes") or []
                              if s in panel.SCOPES]
                    if not scopes:
                        self._send(400, panel.render_keys(
                            service.store.list_api_keys(),
                            error="Escolha pelo menos um escopo."))
                        return
                    key = panel.new_api_key()
                    key_id = service.store.create_api_key(
                        (form.get("name") or [""])[0].strip(),
                        panel.hash_api_key(key), ",".join(scopes))
                    service.store.audit("painel", "api_key.created",
                                        "api_key", key_id)
                    self._send(201, panel.render_keys(
                        service.store.list_api_keys(), created_key=key))
                    return
                match = re.fullmatch(r"/painel/chaves/(\d+)/revogar", path)
                if match:
                    key_id = int(match.group(1))
                    if service.store.revoke_api_key(key_id):
                        service.store.audit("painel", "api_key.revoked",
                                            "api_key", key_id)
                    self._redirect("/painel/chaves")
                    return
                self._send_json(404, {"error": "not_found"})

            # -- página de status ----------------------------------------

            def _handle_status_page(self, session_name=None):
                if not self._status_token_ok():
                    self._send(401, "<h1>Não autorizado</h1><p>Abra a página com o token.</p>")
                    return
                worker = self._resolve_worker(session_name)
                if worker is None:
                    return
                account_id = None if session_name else self._account_id_param()
                view = worker.login_display()
                self._send(200, render_status_page(
                    worker, view, self._token_suffix(account_id),
                    base_path=self._base_path(session_name)))

            def _handle_login_state(self, session_name=None):
                """GET /login: estado do login em JSON, para o Chatwoot
                mostrar o QR e a verificação dentro dele, sem abrir a
                página de status. Mesmo token da página de status."""
                if not self._status_token_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                worker = self._resolve_worker(session_name)
                if worker is None:
                    return
                view = worker.login_display()
                if not isinstance(view, dict):
                    view = {"error": "resposta inesperada do TikSocket"}
                prompt = view.get("prompt") or {}
                # O TikSocket nem sempre marca needs_code quando a
                # verificação é por código (ex.: código de 6 dígitos por
                # e-mail): em estado "verify" o código é o caminho real,
                # então o flag é derivado aqui para o Chatwoot (e a
                # página) mostrarem o campo sempre.
                prompt = dict(prompt)
                prompt["needs_code"] = bool(
                    prompt.get("needs_code")
                    or (view.get("state") or "") in ("verify", "verificacao"))
                payload = {
                    "state": view.get("state") or "",
                    "status": view.get("status") or "",
                    "profile": view.get("profile") or {},
                    "qr": view.get("qr") or {},
                    "prompt": prompt,
                }
                if view.get("error"):
                    payload["error"] = view.get("error")
                self._send_json(200, payload)

            def _handle_screenshot(self, session_name=None):
                if not self._status_token_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                worker = self._resolve_worker(session_name)
                if worker is None:
                    return
                # O TikSocket às vezes devolve 500 transitório ("Server got
                # itself in trouble") e a imagem do quebra-cabeça não
                # carrega: tenta de novo UMA vez após ~1 s antes de
                # desistir.
                last_exc = None
                for attempt in range(2):
                    try:
                        image = worker.tiktok.puzzle_screenshot()
                    except Exception as exc:  # noqa: BLE001
                        # 404/409 = sem screenshot neste passo ou login
                        # encerrado: estado tratavel, nao adianta repetir
                        # nem virar 502/500 na pagina.
                        if getattr(exc, "status", None) in (404, 409):
                            self._send_json(404, {
                                "error": "screenshot_unavailable",
                                "message": str(exc),
                            })
                            return
                        last_exc = exc
                        if attempt == 0:
                            time.sleep(1)
                        continue
                    self._send(200, image, "image/jpeg")
                    return
                self._send_json(
                    502, {"error": f"screenshot_unavailable: {last_exc}"}
                )

            @staticmethod
            def _parse_tap_json(payload):
                """Lê as coordenadas do corpo JSON de /login/tap.

                Devolve (x, y) ou (x, y, x2, y2); None quando algum número
                é inválido. x/y ausentes valem 0.5, como no formulário;
                x2 ausente (ou null) significa um toque só.
                """

                def _num(value, default=None):
                    if value is None:
                        return default
                    if isinstance(value, bool):
                        return None
                    try:
                        return float(value)
                    except (TypeError, ValueError):
                        return None

                x = _num(payload.get("x"), 0.5)
                y = _num(payload.get("y"), 0.5)
                if x is None or y is None:
                    return None
                if payload.get("x2") is not None:
                    x2 = _num(payload.get("x2"))
                    y2 = _num(payload.get("y2"), 0.5)
                    if x2 is None or y2 is None:
                        return None
                    return (x, y, x2, y2)
                return (x, y)

            def _handle_login_action(self, path, session_name=None):
                if not self._status_token_ok():
                    self._send_json(401, {"error": "unauthorized"})
                    return
                worker = self._resolve_worker(session_name)
                if worker is None:
                    return
                body = self._read_body()
                content_type = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in content_type:
                    # Modo JSON (Chatwoot): responde JSON, sem redirect.
                    try:
                        payload = json.loads(body) if body else {}
                    except ValueError:
                        self._send_json(400, {"error": "invalid_json"})
                        return
                    if not isinstance(payload, dict):
                        self._send_json(400, {"error": "invalid_json"})
                        return
                    if payload.get("account_id") and not session_name:
                        worker = worker_for(payload.get("account_id"))
                    try:
                        if path == "/login/code":
                            code = str(payload.get("code") or "").strip()
                            if not code:
                                self._send_json(400, {"error": "missing_code"})
                                return
                            worker.submit_code(code)
                        elif path == "/login/tap":
                            coords = self._parse_tap_json(payload)
                            if coords is None:
                                self._send_json(400, {"error": "invalid_numbers"})
                                return
                            worker.tap_login(*coords)
                        elif path == "/login/press":
                            try:
                                index = int(payload.get("index"))
                            except (TypeError, ValueError):
                                self._send_json(400, {"error": "invalid_index"})
                                return
                            worker.press_login_button(index)
                        elif path == "/login/qr":
                            worker.request_new_qr()
                        elif path == "/login/email":
                            worker.tap_email_option()
                    except Exception as exc:  # noqa: BLE001
                        self._send_json(502, {"error": str(exc)})
                        return
                    self._send_json(200, {"ok": True})
                    return
                # Modo formulário (página de status/painel). A ação roda
                # em segundo plano com espera curta: erro rápido ainda
                # vira 502 aqui, mas ação lenta não segura a resposta
                # até o proxy desistir — redireciona logo (preservando
                # prefixo /conta/<sessão>, token e cookie) e a ação
                # continua; erro tardio vai para a nota/log do worker.
                form = parse_qs(body.decode("utf-8", "replace"))
                try:
                    action = self._form_login_action(path, worker, form)
                except Exception as exc:  # noqa: BLE001
                    self._send(502, f"<h1>Erro</h1><p>{_esc(exc)}</p>")
                    return
                error = self._run_form_login_action(path, worker, action)
                if error is not None:
                    self._send(502, f"<h1>Erro</h1><p>{_esc(error)}</p>")
                    return
                account_id = (None if session_name
                              else self._account_id_param())
                self._redirect(
                    self._base_path(session_name) + "/"
                    + self._token_suffix(account_id))

            @staticmethod
            def _form_login_action(path, worker, form):
                """Monta a ação do formulário já validando os números,
                para erro de digitação responder na hora, sem thread."""
                if path == "/login/code":
                    code = (form.get("code") or [""])[0].strip()
                    return lambda: worker.submit_code(code)
                if path == "/login/tap":
                    x = float((form.get("x") or ["0.5"])[0])
                    y = float((form.get("y") or ["0.5"])[0])
                    x2_raw = (form.get("x2") or [""])[0]
                    y2_raw = (form.get("y2") or [""])[0]
                    if x2_raw:
                        x2 = float(x2_raw)
                        y2 = float(y2_raw or "0.5")
                        return lambda: worker.tap_login(x, y, x2, y2)
                    return lambda: worker.tap_login(x, y)
                if path == "/login/press":
                    index = int((form.get("index") or ["0"])[0])
                    return lambda: worker.press_login_button(index)
                if path == "/login/qr":
                    return worker.request_new_qr
                if path == "/login/email":
                    return worker.tap_email_option
                raise ValueError(f"ação de login desconhecida: {path}")

            @staticmethod
            def _note_worker(worker, message):
                note = getattr(worker, "note", None)
                if note is None:
                    return
                try:
                    note(message)
                except Exception:  # noqa: BLE001 - nota não pode quebrar a ação
                    pass

            def _run_form_login_action(self, path, worker, action):
                """Roda a ação em thread esperando só
                _FORM_LOGIN_WAIT_SECONDS. Devolve a exceção se ela
                falhar dentro da espera; None se der certo ou se ainda
                estiver rodando (nesse caso ela continua em segundo
                plano e um erro tardio é registrado na nota do worker).
                """
                done = threading.Event()
                lock = threading.Lock()
                state = {}

                def run():
                    try:
                        action()
                    except Exception as exc:  # noqa: BLE001
                        with lock:
                            state["error"] = exc
                            late = state.get("timed_out", False)
                        if late:
                            self._note_worker(
                                worker,
                                f"Erro tardio na ação de login {path} "
                                f"(o formulário já tinha voltado para a "
                                f"página de status): {exc}")
                    finally:
                        done.set()

                threading.Thread(target=run, daemon=True).start()
                if done.wait(_FORM_LOGIN_WAIT_SECONDS):
                    return state.get("error")
                with lock:
                    if "error" in state:
                        return state["error"]
                    state["timed_out"] = True
                self._note_worker(
                    worker,
                    f"Ação de login {path} demorou mais de "
                    f"{_FORM_LOGIN_WAIT_SECONDS:g} s e continua em "
                    f"segundo plano; atualize a página em alguns "
                    f"segundos para ver o resultado.")
                return None

            # -- cadastro da caixa (endpoint do Chatwoot) ----------------

            def _handle_register_inbox(self, session_name=None):
                # Falhar fechado: sem BRIDGE_STATUS_TOKEN configurado o
                # endpoint fica desativado — nunca aceitar cadastro sem
                # autenticação.
                token = self.config_status_token
                auth = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
                if not token or not auth or not hmac.compare_digest(auth, token):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                body = self._read_body()
                try:
                    payload = json.loads(body)
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": "invalid_json"})
                    return
                identifier = (payload.get("identifier") or "").strip()
                secret = (payload.get("secret") or "").strip()
                if not identifier or not secret:
                    self._send_json(400, {"error": "missing_fields"})
                    return
                query = parse_qs(urlparse(self.path).query)
                account_id = (payload.get("account_id")
                              or payload.get("tiktok_account_id")
                              or (query.get("account_id") or [None])[0])
                # O prefixo /conta/<sessão> manda: é ele que o Chatwoot
                # da segunda pessoa usa na URL da caixa. Sem prefixo,
                # vale session_name do corpo/query (legado).
                if session_name:
                    account_id = None
                session_name = (session_name
                                or payload.get("session_name")
                                or (query.get("session_name") or [None])[0])
                try:
                    if manager:
                        result = manager.register_inbox(
                            identifier, secret,
                            webhook_url=payload.get("webhook_url"),
                            inbox_name=payload.get("inbox_name"),
                            account_id=account_id,
                            session_name=session_name)
                    elif session_name or account_id:
                        # Sem manager só existe a conta padrão: sessão/
                        # conta indicada que não é ela é erro claro.
                        _worker, _account, error = worker_for_session(
                            session_name) if session_name else (None, None,
                                                                "account_not_found")
                        if error:
                            raise LookupError(session_name or account_id)
                        service.register_inbox(
                            identifier, secret,
                            webhook_url=payload.get("webhook_url"),
                            inbox_name=payload.get("inbox_name"))
                        result = {}
                    else:
                        service.register_inbox(
                            identifier, secret,
                            webhook_url=payload.get("webhook_url"),
                            inbox_name=payload.get("inbox_name"))
                        result = {}
                except LookupError:
                    self._send_json(404, {
                        "error": "account_not_found",
                        "session_name": session_name,
                        "message": "Nenhuma conta com essa sessão. "
                                   "Confira a URL /conta/<sessão>."})
                    return
                except ValueError:
                    # Segunda caixa sem BRIDGE_MASTER_KEY: recusa em vez
                    # de gravar secret em texto puro ou sobrescrever a
                    # caixa da conta padrão.
                    self._send_json(400, {"error": "master_key_required"})
                    return
                self._send_json(200, {"ok": True, **result})

            # -- webhook do Chatwoot --------------------------------------

            def _handle_webhook(self, session_name=None):
                body = self._read_body()
                if session_name:
                    # URL /conta/<sessão>/webhook/chatwoot (bridge_url
                    # com prefixo): sessão inexistente é erro claro; o
                    # roteamento continua pelo secret que assinou.
                    _worker, _account, error = worker_for_session(
                        session_name)
                    if error == "account_not_found":
                        self._send_json(404, {
                            "error": "account_not_found",
                            "session_name": session_name})
                        return
                # O secret é o efetivo (env primeiro, senão o cadastro via
                # /register-inbox). Sem secret nenhum, recusa tudo: sem
                # caixa não há assinatura válida para conferir.
                candidates = (manager.webhook_secrets() if manager else
                              [(None, service.effective_webhook_secret())])
                matched_connection = None
                for connection_id, secret in candidates:
                    if secret and verify_signature(
                        secret,
                        self.headers.get("X-Chatwoot-Timestamp"),
                        self.headers.get("X-Chatwoot-Signature"),
                        body,
                    ):
                        matched_connection = connection_id
                        break
                else:
                    self._send_json(401, {"error": "invalid_signature"})
                    return
                try:
                    payload = json.loads(body)
                except ValueError:
                    self._send_json(400, {"error": "invalid_json"})
                    return
                target = (manager.handle_outbound if manager
                          else service.handle_outbound)
                args = ((payload, matched_connection) if manager
                        else (payload,))
                threading.Thread(
                    target=target, args=args, daemon=True
                ).start()
                self._send_json(200, {"ok": True})

        Handler.config_status_token = config.bridge_status_token
        server = ThreadingHTTPServer((config.bridge_host, config.bridge_port), Handler)
        server.daemon_threads = True
        return server

    def start(self):
        server = self.build_server()
        self.service.note(
            f"Ponte ouvindo em {self.config.bridge_host}:{self.config.bridge_port}"
        )
        server.serve_forever()


def render_status_page(service, view, token_suffix, base_path=""):
    """Página simples, pensada para abrir no celular (é por ela que o QR é
    escaneado). Sem dependência externa; o único JavaScript é o
    auto-refresh leve enquanto aguarda login (para ao conectar e não
    recarrega com campo focado/código digitado)."""
    state = _esc(view.get("state") or service.connection)
    status = _esc(view.get("status") or "")
    profile = view.get("profile") or {}
    username = _esc(profile.get("username") or profile.get("nickname") or "")
    qr = view.get("qr") or {}
    prompt = view.get("prompt") or {}
    error = view.get("error")

    if state == "open":
        state_text = "Conectado — o robô está logado no TikTok."
    elif state == "qr":
        state_text = "Aguardando login — escaneie o QR abaixo com o celular."
    elif state == "verify":
        state_text = "Verificação — o TikTok pediu para confirmar que é você."
    elif state == "starting":
        state_text = "Iniciando login..."
    else:
        state_text = f"Estado: {state or service.connection}"

    qr_html = ""
    if state == "qr" and qr.get("image"):
        qr_html = (
            '<p>Escaneie com o TikTok no celular: Perfil, ícone de escanear no canto superior.</p>'
            f'<img src="{_esc(qr["image"])}" alt="QR de login do TikTok" class="qr">'
            '<form method="post" action="' + base_path + '/login/qr' + token_suffix + '">'
            '<button type="submit">Gerar outro QR</button></form>'
        )
    elif state not in ("open", "aberto", "verify", "verificacao"):
        # Sem QR ainda (ex.: estado "none", login nunca iniciado): o botão
        # precisa aparecer aqui também, senão não há como pedir o QR.
        qr_html = (
            '<p>O QR ainda não apareceu. Toque em Pedir QR, a página atualiza sozinha quando ele aparecer.</p>'
            '<form method="post" action="' + base_path + '/login/qr' + token_suffix + '">'
            '<button type="submit">Pedir QR</button></form>'
        )

    prompt_html = ""
    if prompt and state in ("verify", "verificacao"):
        title = _esc(prompt.get("title") or "Verificação do TikTok")
        lines = "".join(f"<li>{_esc(line)}</li>" for line in prompt.get("lines") or [])
        # Os botões do TikTok viram botões de verdade na página: cada um
        # clica pelo número que o TikSocket detectou (sem coordenadas, não
        # erra quando o modal muda de lugar). O número vem no 'i' de cada
        # botão; sem ele, vale a posição na lista.
        buttons_html = ""
        for pos, button in enumerate(prompt.get("buttons") or []):
            label = button.get("label") or button.get("text") or ""
            if not label:
                continue
            idx = button.get("i")
            if idx is None:
                idx = pos
            buttons_html += (
                '<form method="post" action="' + base_path + '/login/press' + token_suffix + '" style="display:inline;">'
                f'<input type="hidden" name="index" value="{int(idx)}">'
                f'<button type="submit">{_esc(label)}</button></form> '
            )
        prompt_html = f"<h2>{title}</h2><ul>{lines}</ul>"
        if buttons_html:
            prompt_html += f"<p>Botões: </p><p>{buttons_html}</p>"
        # Campo de código/email só quando a verificação pede código:
        # estado "verify" (o TikSocket nem sempre marca needs_code) ou
        # needs_code explícito. No estado QR puro, mostrar o campo só
        # confunde — o caminho é escanear.
        if prompt.get("needs_code") or state in ("verify", "verificacao"):
            prompt_html += (
                '<form method="post" action="' + base_path + '/login/email' + token_suffix + '">'
                '<button type="submit">Enviar código por email</button></form>'
                '<form method="post" action="' + base_path + '/login/code' + token_suffix + '">'
                '<label>Código recebido por SMS ou e-mail: '
                '<input name="code" inputmode="numeric" autocomplete="one-time-code"></label> '
                '<button type="submit">Enviar código</button></form>'
            )
        if prompt.get("captcha") or prompt.get("has_screenshot"):
            prompt_html += (
                '<p>Quebra-cabeça: arraste a peça até o buraco. Veja a foto e informe '
                "as coordenadas (0 a 1) de onde a peça está e para onde ela vai.</p>"
                f'<img src="{base_path}/login/screenshot{token_suffix}" alt="Quebra-cabeça" class="captcha">'
                '<form method="post" action="' + base_path + '/login/tap' + token_suffix + '">'
                '<label>De x: <input name="x" value="0.3" size="4"></label> '
                '<label>y: <input name="y" value="0.5" size="4"></label><br>'
                '<label>Para x: <input name="x2" value="0.7" size="4"></label> '
                '<label>y: <input name="y2" value="0.5" size="4"></label> '
                '<button type="submit">Arrastar</button></form>'
            )

    error_html = f'<p style="color:#f87171;">Erro: {_esc(error)}</p>' if error else ""
    inbox_id = service.effective_inbox_identifier()
    if inbox_id:
        registered = (service.store.registered_inbox() or {}
                      if service.is_default else {})
        inbox_name = registered.get("inbox_name") or ""
        label = f"{_esc(inbox_name)} ({_esc(inbox_id)})" if inbox_name else _esc(inbox_id)
        inbox_html = f"<p>Caixa do Chatwoot: <strong>{label}</strong></p>"
    else:
        inbox_html = (
            "<p><strong>nenhuma caixa cadastrada ainda</strong> — crie a caixa "
            "TikTok Lite no Chatwoot; o cadastro é automático.</p>"
        )
    connected = state in ("open", "aberto", "connected", "confirmado",
                          "confirmed")
    auto_refresh = "" if connected else panel.AUTO_REFRESH_JS
    counters = service.counters
    lines = "".join(f"<li>{_esc(line)}</li>" for line in reversed(service.recent_lines))

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark">
<title>TikTok — ponte para o Chatwoot</title>
<style>
:root {{ color-scheme: dark; }}
* {{ box-sizing: border-box; }}
body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 0; background: #000; color: #f5f5f7; line-height: 1.5; }}
main {{ max-width: 640px; margin: 0 auto; padding: 20px 16px 40px; }}
h1 {{ font-size: 1.4rem; margin: 0 0 16px; letter-spacing: -0.01em; }}
h2 {{ font-size: 1.05rem; margin: 0 0 12px; }}
p {{ margin: 8px 0; color: #d6d6dc; }}
strong {{ color: #fff; }}
.card {{ background: #101014; border: 1px solid #23232b; border-radius: 16px; padding: 16px; margin: 0 0 14px; }}
button, input {{ font-size: 1rem; min-height: 44px; padding: 10px 14px; margin: 4px 4px 4px 0; border-radius: 12px; }}
button {{ background: #0356c5; color: #fff; border: 0; font-weight: 600; cursor: pointer; }}
button:active {{ background: #02479f; }}
input {{ background: #1a1a21; color: #fff; border: 1px solid #2e2e38; max-width: 100%; }}
input:focus {{ outline: 2px solid #0356c5; outline-offset: 1px; }}
label {{ color: #d6d6dc; }}
ul {{ padding-left: 1.2em; margin: 8px 0; color: #d6d6dc; }}
li {{ margin: 4px 0; overflow-wrap: anywhere; }}
img.qr {{ width: 100%; max-width: 320px; display: block; background: #fff; padding: 12px; border-radius: 16px; margin: 12px 0; }}
img.captcha {{ width: 100%; max-width: 480px; display: block; border-radius: 16px; margin: 12px 0; }}
.log {{ list-style: none; padding: 0; margin: 0; font-size: 0.85rem; }}
.log li {{ padding: 8px 0; border-top: 1px solid #23232b; margin: 0; }}
.log li:first-child {{ border-top: 0; }}
a.refresh {{ display: inline-flex; align-items: center; min-height: 44px; padding: 10px 16px; background: #1a1a21; border: 1px solid #2e2e38; border-radius: 12px; color: #fff; text-decoration: none; font-weight: 600; }}
@media (max-width: 480px) {{ main {{ padding: 16px 12px 32px; }} button {{ width: 100%; margin-right: 0; }} form[style] button {{ width: auto; }} }}
</style>
</head>
<body>
<main>
<h1>TikTok — ponte para o Chatwoot</h1>
<section class="card">
<p><strong>{state_text}</strong>{f" ({status})" if status else ""}</p>
{f"<p>Conta: @{username}</p>" if username else ""}
{inbox_html}
{error_html}
{qr_html}
{prompt_html}
</section>
<section class="card">
<h2>Números</h2>
<ul>
<li>DMs recebidas: {counters["dm_recebida"]}</li>
<li>Comentários recebidos: {counters["comentario_recebido"]}</li>
<li>Respostas enviadas: {counters["enviada"]}</li>
<li>Erros: {counters["erro"]}</li>
<li>Última DM: {_esc(service.last_dm_at or "-")}</li>
<li>Último comentário: {_esc(service.last_comment_at or "-")}</li>
<li>Último envio: {_esc(service.last_send_at or "-")}</li>
</ul>
</section>
<section class="card">
<h2>Últimos eventos</h2>
<ul class="log">{lines or "<li>Nada ainda.</li>"}</ul>
</section>
<p><a class="refresh" href="{base_path}/{token_suffix}">Atualizar</a></p>
</main>
{auto_refresh}
</body>
</html>"""
