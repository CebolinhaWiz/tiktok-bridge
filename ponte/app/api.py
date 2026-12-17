"""REST API v1 da ponte (só stdlib, sem framework).

Autenticação: ``Authorization: Bearer <api_key>``. A chave é mostrada uma
única vez na criação; no banco fica só o SHA-256 dela. Escopos:
accounts:read, accounts:write, connections:read, connections:write,
messages:send, events:read e admin (tudo).

Bootstrap: o BRIDGE_STATUS_TOKEN funciona como admin para criar a
primeira chave (POST /api/v1/api-keys). Depois disso, use a chave.

Workers multi-conta: cada conta tem sessão TikSocket e worker
próprios (até BRIDGE_MAX_ACCOUNTS simultâneos). Login por conta em
/accounts/{id}/login (QR/código) e envio pela conta certa em
/accounts/{id}/messages. Conta acima do limite devolve
409 account_limit_reached. Idempotency-Key evita reenvio em retry.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import urllib.error
import urllib.request
import uuid

SCOPES = {
    "accounts:read", "accounts:write", "connections:read",
    "connections:write", "messages:send", "events:read", "admin",
}


def _hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


class Api:
    def __init__(self, config, service, manager=None):
        self.config = config
        self.service = service
        self.manager = manager
        self.store = service.store

    def _sync_workers(self):
        if self.manager:
            self.manager.sync()

    def _worker_for(self, account):
        """(service, erro_dict_ou_None) do worker da conta."""
        if self.manager:
            service, error = self.manager.ensure_worker(account["id"])
            if service:
                return service, None
            return None, (409, {"error": error,
                                "detail": "conta sem worker ativo"
                                " (limite BRIDGE_MAX_ACCOUNTS)"})
        if account["session_name"] != self.config.tiktok_account:
            return None, (409, {"error": "account_not_connected",
                                "detail": "conta sem worker ativo nesta ponte"})
        return self.service, None

    def _enrich_account(self, account):
        if account and self.manager:
            account = dict(account)
            account["worker_active"] = self.manager.worker_active(
                account["id"])
        return account

    # -- autenticação ------------------------------------------------------

    def _auth(self, headers):
        auth = headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        if not token:
            return None
        status_token = self.config.bridge_status_token
        if status_token and hmac.compare_digest(token, status_token):
            return {"id": 0, "name": "status-token", "scopes": ["admin"]}
        return self.store.authenticate_api_key(_hash_key(token))

    @staticmethod
    def _can(principal, scope):
        return "admin" in principal["scopes"] or scope in principal["scopes"]

    # -- despacho ------------------------------------------------------------

    def handle(self, method, path, query, headers, body):
        """Devolve (status, payload_dict)."""
        route = path.rstrip("/") or "/api/v1"
        if route == "/api/v1/health" and method == "GET":
            return 200, {"status": "ok", "version": "v1"}
        if route == "/api/v1/openapi.json" and method == "GET":
            return 200, openapi_spec()

        principal = self._auth(headers)
        if principal is None:
            return 401, {"error": "unauthorized"}

        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            return 400, {"error": "invalid_json"}
        if not isinstance(payload, dict):
            return 400, {"error": "invalid_json"}

        parts = [p for p in route.split("/") if p]  # api, v1, recurso, id?, ação?
        resource = parts[2] if len(parts) > 2 else ""
        item_id = None
        if len(parts) > 3 and parts[3].isdigit():
            item_id = int(parts[3])
        action = parts[4] if len(parts) > 4 else ""
        subaction = parts[5] if len(parts) > 5 else ""

        handler = {
            "api-keys": self._api_keys,
            "accounts": self._accounts,
            "connections": self._connections,
            "events": self._events,
        }.get(resource)
        if handler is None:
            return 404, {"error": "not_found"}
        try:
            return handler(principal, method, item_id, action, query,
                           headers, payload, subaction)
        except sqlite3.IntegrityError:
            return 409, {"error": "conflict"}
        except ValueError as exc:
            return 400, {"error": str(exc)}

    def _require(self, principal, scope):
        return None if self._can(principal, scope) else (
            403, {"error": "forbidden", "scope": scope})

    # -- api keys ------------------------------------------------------------

    def _api_keys(self, principal, method, item_id, action, query, headers,
                  payload, subaction=""):
        denied = self._require(principal, "admin")
        if denied:
            return denied
        if method == "GET" and item_id is None:
            return 200, {"data": self.store.list_api_keys()}
        if method == "POST" and item_id is None:
            scopes = payload.get("scopes") or []
            if isinstance(scopes, str):
                scopes = [s.strip() for s in scopes.split(",") if s.strip()]
            unknown = [s for s in scopes if s not in SCOPES]
            if unknown:
                return 400, {"error": "unknown_scopes", "scopes": unknown}
            if not scopes:
                return 400, {"error": "missing_scopes"}
            key = "tbk_" + secrets.token_urlsafe(32)
            key_id = self.store.create_api_key(
                str(payload.get("name") or ""), _hash_key(key),
                ",".join(scopes))
            self.store.audit(principal["name"], "api_key.created",
                             "api_key", key_id)
            return 201, {"id": key_id, "name": payload.get("name") or "",
                         "scopes": scopes, "api_key": key,
                         "note": "guarde agora: a chave nao e mostrada de novo"}
        if method == "DELETE" and item_id is not None:
            if not self.store.revoke_api_key(item_id):
                return 404, {"error": "not_found"}
            self.store.audit(principal["name"], "api_key.revoked",
                             "api_key", item_id)
            return 200, {"ok": True}
        return 404, {"error": "not_found"}

    # -- contas ----------------------------------------------------------------

    def _accounts(self, principal, method, item_id, action, query, headers,
                  payload, subaction=""):
        if action == "messages" and method == "POST" and item_id is not None:
            return self._send_message(principal, item_id, headers, payload)
        if action == "login" and item_id is not None:
            return self._account_login(
                principal, method, item_id, subaction, payload)
        if method == "GET":
            denied = self._require(principal, "accounts:read")
            if denied:
                return denied
            if item_id is None:
                return 200, {"data": [self._enrich_account(a) for a in
                                      self.store.list_accounts()],
                             "max_accounts":
                                 self.config.bridge_max_accounts}
            account = self.store.get_account(item_id)
            return ((200, self._enrich_account(account)) if account
                    else (404, {"error": "not_found"}))
        denied = self._require(principal, "accounts:write")
        if denied:
            return denied
        if method == "POST" and item_id is None:
            session = str(payload.get("session_name") or "").strip()
            if not session or not re.fullmatch(r"[\w.-]+", session):
                return 400, {"error": "invalid_session_name"}
            account = self.store.create_account({
                "name": str(payload.get("name") or ""),
                "username": str(payload.get("username") or "").lstrip("@"),
                "session_name": session,
                "proxy_url": str(payload.get("proxy_url") or ""),
            })
            self.store.audit(principal["name"], "account.created",
                             "tiktok_account", account["id"])
            self._sync_workers()
            return 201, self._enrich_account(
                self.store.get_account(account["id"]))
        if method in ("PATCH", "PUT") and item_id is not None:
            if not self.store.get_account(item_id):
                return 404, {"error": "not_found"}
            data = {k: str(payload[k]) for k in
                    ("name", "username", "session_name", "proxy_url")
                    if k in payload}
            if "session_name" in data and not re.fullmatch(
                    r"[\w.-]+", data["session_name"]):
                return 400, {"error": "invalid_session_name"}
            updated = self.store.update_account(item_id, data)
            self._sync_workers()
            return 200, self._enrich_account(updated)
        if method == "DELETE" and item_id is not None:
            if item_id == self.store.default_account_id:
                return 409, {"error": "default_account"}
            if not self.store.get_account(item_id):
                return 404, {"error": "not_found"}
            if not self.store.delete_account(item_id):
                return 409, {"error": "account_has_connections"}
            self.store.audit(principal["name"], "account.deleted",
                             "tiktok_account", item_id)
            self._sync_workers()
            return 200, {"ok": True}
        return 404, {"error": "not_found"}

    def _account_login(self, principal, method, account_id, subaction,
                       payload):
        """Login QR/código da conta, na sessão TikSocket dela.

        Exige accounts:write (o QR é credencial de login). A segunda
        conta loga aqui enquanto a padrão segue conectada."""
        denied = self._require(principal, "accounts:write")
        if denied:
            return denied
        account = self.store.get_account(account_id)
        if not account:
            return 404, {"error": "not_found"}
        worker, error = self._worker_for(account)
        if error:
            return error
        try:
            if method == "GET" and not subaction:
                view = worker.login_display()
                return 200, {"account_id": account_id,
                             "state": view.get("state") or "",
                             "status": view.get("status") or "",
                             "profile": view.get("profile") or {},
                             "qr": view.get("qr") or {},
                             "prompt": view.get("prompt") or {}}
            if method == "GET" and subaction == "screenshot":
                image = worker.tiktok.puzzle_screenshot()
                return 200, {"account_id": account_id,
                             "image_base64": base64.b64encode(
                                 image).decode()}
            if method == "POST" and subaction == "qr":
                worker.request_new_qr()
                return 200, {"ok": True, "account_id": account_id}
            if method == "POST" and subaction == "code":
                code = str(payload.get("code") or "").strip()
                if not code:
                    return 400, {"error": "missing_code"}
                worker.tiktok.submit_code(code)
                return 200, {"ok": True, "account_id": account_id}
            if method == "POST" and subaction == "email":
                worker.tap_email_option()
                return 200, {"ok": True, "account_id": account_id}
            if method == "POST" and subaction == "press":
                worker.tiktok.press(int(payload.get("index")))
                return 200, {"ok": True, "account_id": account_id}
            if method == "POST" and subaction == "tap":
                worker.tiktok.tap(
                    float(payload.get("x", 0.5)), float(payload.get("y", 0.5)),
                    payload.get("x2"), payload.get("y2"))
                return 200, {"ok": True, "account_id": account_id}
        except (TypeError, ValueError):
            return 400, {"error": "invalid_numbers"}
        except Exception as exc:  # noqa: BLE001
            return 502, {"error": "tiktok_login_failed",
                         "detail": str(exc)[:200]}
        return 404, {"error": "not_found"}

    def _send_message(self, principal, account_id, headers, payload):
        denied = self._require(principal, "messages:send")
        if denied:
            return denied
        account = self.store.get_account(account_id)
        if not account:
            return 404, {"error": "not_found"}
        chat_id = str(payload.get("chat_id") or "").strip()
        text = str(payload.get("text") or "").strip()
        if not chat_id or not text:
            return 400, {"error": "missing_fields"}
        idem = headers.get("Idempotency-Key", "").strip()
        if idem:
            saved = self.store.get_idempotent(account_id, idem)
            if saved:
                return 200, json.loads(saved)
        worker, error = self._worker_for(account)
        if error:
            return error
        client_id = str(payload.get("client_id") or uuid.uuid4())
        try:
            result = worker.tiktok.send_message(chat_id, text, client_id)
        except Exception as exc:  # noqa: BLE001
            self.store.create_event(
                "message.failed",
                {"chat_id": chat_id, "error": str(exc)[:200]},
                account_id=account_id, status="failed")
            return 502, {"error": "tiktok_send_failed", "detail": str(exc)[:200]}
        response = {"ok": True, "account_id": account_id,
                    "chat_id": chat_id, "client_id": client_id,
                    "result": result if isinstance(result, dict) else {}}
        event_id = self.store.create_event(
            "message.sent", {"chat_id": chat_id, "client_id": client_id},
            account_id=account_id, status="delivered")
        response["event_id"] = event_id
        if idem:
            self.store.save_idempotent(account_id, idem, json.dumps(response))
        return 200, response

    # -- conexões ---------------------------------------------------------------

    def _connections(self, principal, method, item_id, action, query, headers,
                     payload, subaction=""):
        if action == "test" and method == "POST" and item_id is not None:
            denied = self._require(principal, "connections:read")
            if denied:
                return denied
            connection = self.store.get_connection(item_id)
            if not connection:
                return 404, {"error": "not_found"}
            return 200, self._test_connection(connection)
        if method == "GET":
            denied = self._require(principal, "connections:read")
            if denied:
                return denied
            if item_id is None:
                account_id = (query.get("account_id") or [None])[0]
                return 200, {"data": self.store.list_connections(
                    int(account_id) if account_id and account_id.isdigit()
                    else None)}
            connection = self.store.get_connection(item_id)
            return (200, connection) if connection else (
                404, {"error": "not_found"})
        denied = self._require(principal, "connections:write")
        if denied:
            return denied
        if method == "POST" and item_id is None:
            account_id = payload.get("tiktok_account_id")
            if not isinstance(account_id, int) or not self.store.get_account(
                    account_id):
                return 400, {"error": "invalid_tiktok_account_id"}
            base_url = str(payload.get("base_url") or "").rstrip("/")
            if base_url and not base_url.startswith(("http://", "https://")):
                return 400, {"error": "invalid_base_url"}
            connection = self.store.create_connection({
                "tiktok_account_id": account_id,
                "name": str(payload.get("name") or ""),
                "base_url": base_url,
                "inbox_identifier": str(payload.get("inbox_identifier") or ""),
                "inbox_name": str(payload.get("inbox_name") or ""),
                "webhook_url": str(payload.get("webhook_url") or ""),
                "secret": payload.get("secret"),
                "active": payload.get("active", True),
            })
            self.store.audit(principal["name"], "connection.created",
                             "chatwoot_connection", connection["id"])
            self._sync_workers()
            return 201, connection
        if method in ("PATCH", "PUT") and item_id is not None:
            if not self.store.get_connection(item_id):
                return 404, {"error": "not_found"}
            data = {}
            for key in ("name", "base_url", "inbox_identifier", "inbox_name",
                        "webhook_url"):
                if key in payload:
                    data[key] = str(payload[key])
            if "tiktok_account_id" in payload:
                if not self.store.get_account(payload["tiktok_account_id"]):
                    return 400, {"error": "invalid_tiktok_account_id"}
                data["tiktok_account_id"] = payload["tiktok_account_id"]
            if "active" in payload:
                data["active"] = bool(payload["active"])
            if payload.get("secret"):
                data["secret"] = payload["secret"]
            updated = self.store.update_connection(item_id, data)
            self._sync_workers()
            return 200, updated
        if method == "DELETE" and item_id is not None:
            if item_id == self.store.default_connection_id:
                return 409, {"error": "default_connection"}
            if not self.store.delete_connection(item_id):
                return 404, {"error": "not_found"}
            self.store.audit(principal["name"], "connection.deleted",
                             "chatwoot_connection", item_id)
            self._sync_workers()
            return 200, {"ok": True}
        return 404, {"error": "not_found"}

    @staticmethod
    def _test_connection(connection):
        base_url = connection["base_url"]
        if not base_url:
            return {"ok": False, "error": "missing_base_url"}
        req = urllib.request.Request(base_url + "/", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return {"ok": True, "status": resp.status,
                        "has_inbox_identifier":
                            connection["has_inbox_identifier"]}
        except urllib.error.HTTPError as exc:
            # Respondeu HTTP: o Chatwoot está de pé (mesmo que 404/401).
            return {"ok": True, "status": exc.code,
                    "has_inbox_identifier": connection["has_inbox_identifier"]}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)[:200]}

    # -- eventos ------------------------------------------------------------------

    def _events(self, principal, method, item_id, action, query, headers,
                payload, subaction=""):
        if method != "GET" or item_id is not None:
            return 404, {"error": "not_found"}
        denied = self._require(principal, "events:read")
        if denied:
            return denied

        def _int(name):
            value = (query.get(name) or [None])[0]
            return int(value) if value and value.isdigit() else None

        return 200, {"data": self.store.list_events(
            account_id=_int("account_id"),
            connection_id=_int("connection_id"),
            type_=(query.get("type") or [None])[0],
            status=(query.get("status") or [None])[0],
            limit=_int("limit") or 50)}


def openapi_spec():
    def op(summary, scope=None):
        item = {"summary": summary, "responses": {"200": {"description": "ok"}}}
        if scope:
            item["x-scope"] = scope
        return item

    return {
        "openapi": "3.0.3",
        "info": {"title": "TikTok Bridge API", "version": "1.0.0"},
        "servers": [{"url": "/api/v1"}],
        "components": {"securitySchemes": {"bearerAuth": {
            "type": "http", "scheme": "bearer"}}},
        "security": [{"bearerAuth": []}],
        "paths": {
            "/health": {"get": op("saude da ponte")},
            "/api-keys": {"get": op("lista chaves", "admin"),
                          "post": op("cria chave (mostrada 1x)", "admin")},
            "/api-keys/{id}": {"delete": op("revoga chave", "admin")},
            "/accounts": {"get": op("lista contas", "accounts:read"),
                          "post": op("cria conta", "accounts:write")},
            "/accounts/{id}": {"get": op("conta", "accounts:read"),
                               "patch": op("edita conta", "accounts:write"),
                               "delete": op("apaga conta", "accounts:write")},
            "/accounts/{id}/messages": {
                "post": op("envia DM (Idempotency-Key)", "messages:send")},
            "/accounts/{id}/login": {
                "get": op("estado/QR do login da conta", "accounts:write")},
            "/accounts/{id}/login/qr": {
                "post": op("pede QR novo da conta", "accounts:write")},
            "/accounts/{id}/login/code": {
                "post": op("envia codigo de verificacao", "accounts:write")},
            "/accounts/{id}/login/email": {
                "post": op("pede codigo por email", "accounts:write")},
            "/accounts/{id}/login/press": {
                "post": op("clica botao da verificacao", "accounts:write")},
            "/accounts/{id}/login/tap": {
                "post": op("arrasta no quebra-cabeca", "accounts:write")},
            "/accounts/{id}/login/screenshot": {
                "get": op("foto do quebra-cabeca (base64)",
                          "accounts:write")},
            "/connections": {"get": op("lista conexoes", "connections:read"),
                             "post": op("cria conexao", "connections:write")},
            "/connections/{id}": {
                "get": op("conexao", "connections:read"),
                "patch": op("edita conexao", "connections:write"),
                "delete": op("apaga conexao", "connections:write")},
            "/connections/{id}/test": {
                "post": op("testa alcance do Chatwoot", "connections:read")},
            "/events": {"get": op("lista eventos", "events:read")},
        },
    }
