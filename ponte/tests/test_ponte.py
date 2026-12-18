"""Testes da ponte TikTok <-> Chatwoot (só stdlib, sem rede externa).

Roda com:  python3 -m unittest discover -s tests -v   (dentro de ponte/)

O teste de fumaça (TestSmoke) sobe um TikSocket falso e um Chatwoot falso
em localhost e prova a ida e a volta completas: DM chegando pelo SSE e
resposta saindo pelo webhook assinado.
"""

import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import unquote, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.chatwoot import ChatwootClient, encode_multipart  # noqa: E402
from app.config import Config  # noqa: E402
from app import server as server_module  # noqa: E402
from app.server import BridgeHTTPServer, verify_signature  # noqa: E402
from app.service import BridgeService  # noqa: E402
from app.store import Store, decrypt_secret, encrypt_secret  # noqa: E402
from app.tiksocket_client import TikSocketError, parse_sse_lines  # noqa: E402


def _test_config(**overrides):
    values = {
        "TIKSOCKET_TOKEN": "token-teste",
        "CHATWOOT_URL": "http://127.0.0.1:9",
        "CHATWOOT_INBOX_IDENTIFIER": "TESTE",
        "CHATWOOT_WEBHOOK_SECRET": "segredo-teste",
        "BRIDGE_DATA_DIR": tempfile.mkdtemp(),
        "COMMENT_POLL_SECONDS": "300",
    }
    values.update(overrides)
    return Config(values)


def _service(**overrides):
    config = _test_config(**overrides)
    store = Store(config.sqlite_path)
    tiktok = mock.MagicMock()
    chatwoot = mock.MagicMock()
    service = BridgeService(config, store, tiktok, chatwoot)
    service.tiktok = tiktok
    service.chatwoot = chatwoot
    return service, store, tiktok, chatwoot


class TestVerifySignature(unittest.TestCase):
    def test_assinatura_valida(self):
        secret = "segredo"
        body = b'{"event":"message_created"}'
        ts = str(int(time.time()))
        signature = "sha256=" + hmac.new(
            secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertTrue(verify_signature(secret, ts, signature, body))

    def test_segredo_errado(self):
        body = b'{"event":"message_created"}'
        ts = str(int(time.time()))
        signature = "sha256=" + hmac.new(
            b"outro", f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertFalse(verify_signature("segredo", ts, signature, body))

    def test_timestamp_velho(self):
        secret = "segredo"
        body = b"{}"
        ts = str(int(time.time()) - 3600)
        signature = "sha256=" + hmac.new(
            secret.encode(), f"{ts}.".encode() + body, hashlib.sha256
        ).hexdigest()
        self.assertFalse(verify_signature(secret, ts, signature, body))

    def test_sem_cabecalhos(self):
        self.assertFalse(verify_signature("segredo", None, None, b"{}"))


class TestParseSSE(unittest.TestCase):
    def test_envelope_com_evento(self):
        lines = [
            b": connected",
            b"",
            b'data: {"account": "default", "event": "messages.upsert", "data": {"chat": {"id": "1"}}}',
            b"",
            b": ping",
            b"",
        ]
        events = list(parse_sse_lines(lines))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "messages.upsert")
        self.assertEqual(events[0][1], {"chat": {"id": "1"}})

    def test_json_invalido_nao_quebra(self):
        events = list(parse_sse_lines([b"data: nao-json", b""]))
        self.assertEqual(events[0][0], "message")
        self.assertIn("_raw", events[0][1])


class TestOutbound(unittest.TestCase):
    def test_dm_de_saida_envia_texto(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 42,
                "content": "Olá, tudo bem?",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
        )
        tiktok.send_message.assert_called_once_with(
            "0:1:2:3", "Olá, tudo bem?", client_id="chatwoot-42"
        )

    def test_nota_privada_nao_envia(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": True,
                "id": 1,
                "content": "nota interna",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
        )
        tiktok.send_message.assert_not_called()

    def test_mensagem_de_entrada_nao_envia(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "incoming",
                "private": False,
                "id": 1,
                "content": "oi",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
        )
        tiktok.send_message.assert_not_called()

    def test_comentario_ate_150_envia(self):
        service, _, tiktok, _ = _service()
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 5,
                "content": "Obrigada pelo comentário!",
                "conversation": {
                    "id": 9,
                    "custom_attributes": {
                        "tiktok_tipo": "comentario",
                        "tiktok_post_id": "123",
                        "tiktok_comment_id": "456",
                    },
                },
            }
        )
        tiktok.reply_comment.assert_called_once_with("123", "456", "Obrigada pelo comentário!")

    def test_comentario_maior_que_150_nao_envia_e_avisa(self):
        service, _, tiktok, chatwoot = _service()
        service.store.save_display_map(9, "tiktok-user-maria")
        service.handle_outbound(
            {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 5,
                "content": "x" * 151,
                "conversation": {
                    "id": 9,
                    "custom_attributes": {
                        "tiktok_tipo": "comentario",
                        "tiktok_post_id": "123",
                        "tiktok_comment_id": "456",
                    },
                },
            }
        )
        tiktok.reply_comment.assert_not_called()
        chatwoot.create_message.assert_called_once()
        args = chatwoot.create_message.call_args
        self.assertIn("150 caracteres", args[0][2])


class TestMultipart(unittest.TestCase):
    def test_anexo_vai_no_corpo(self):
        body, content_type = encode_multipart(
            [("content", "oi"), ("echo_id", "abc")],
            [("attachments[]", "imagem.jpg", "image/jpeg", b"\xff\xd8\xff")],
        )
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="attachments[]"; filename="imagem.jpg"', body)
        self.assertIn(b"\xff\xd8\xff", body)
        self.assertIn(b'name="content"\r\n\r\noi\r\n', body)


class TestEnsureConversation(unittest.TestCase):
    def test_reusa_conversa_aberta(self):
        client = ChatwootClient("http://x", "T")
        with mock.patch.object(
            client, "list_conversations", return_value=[{"id": 5, "status": "resolved"}, {"id": 7, "status": "open"}]
        ), mock.patch.object(client, "create_conversation") as create:
            self.assertEqual(client.ensure_conversation("s1"), 7)
            create.assert_not_called()

    def test_cria_quando_nao_ha_aberta(self):
        client = ChatwootClient("http://x", "T")
        with mock.patch.object(client, "list_conversations", return_value=[]), mock.patch.object(
            client, "create_conversation", return_value={"id": 9}
        ) as create:
            self.assertEqual(client.ensure_conversation("s1", {"a": "b"}), 9)
            create.assert_called_once()


# ---------------------------------------------------------------------------
# Teste de fumaça com TikSocket e Chatwoot falsos em localhost
# ---------------------------------------------------------------------------


def _free_port():
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class _StubState:
    def __init__(self):
        self.chatwoot_calls = []
        self.tiksocket_sends = []
        self.lock = threading.Lock()


def _make_stub_tiksocket(state, chatwoot_port_holder):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._json({"ok": True})
            elif parsed.path == "/api/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                event = {
                    "account": "default",
                    "event": "messages.upsert",
                    "data": {
                        "chat": {"id": "0:1:2:3", "name": "Maria", "unread": True, "avatar": ""},
                        "messages": [
                            {
                                "id": "m100",
                                "chat_id": "0:1:2:3",
                                "kind": "text",
                                "text": "Oi, quero saber do curso",
                                "from_me": False,
                            }
                        ],
                    },
                }
                self.wfile.write(b": connected\n\n")
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()
                time.sleep(1.5)
            elif parsed.path == "/api/accounts/default/chats":
                self._json({"chats": [{"id": "0:1:2:3", "name": "Maria", "unread": False, "avatar": ""}]})
            elif parsed.path.endswith("/messages"):
                self._json({"messages": []})
            elif parsed.path == "/api/accounts/default/login":
                self._json({"state": "open", "status": "open", "profile": {"username": "nexia"}})
            elif parsed.path == "/api/accounts/default/notifications":
                self._json({"notifications": []})
            elif parsed.path == "/api/accounts/default/me":
                self._json({"connected": True, "profile": {"username": "nexia"}})
            elif "/users/nexia/posts" in parsed.path:
                self._json({"posts": []})
            else:
                self._json({"error": "not_found"}, status=404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if self.path.endswith("/messages"):
                with state.lock:
                    state.tiksocket_sends.append(json.loads(body))
                self._json({"id": "sent1", "pending": False, "repeated": False})
            else:
                self._json({"ok": True})

    return Handler


def _make_stub_chatwoot(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.endswith("/conversations"):
                self._json([])
            else:
                self._json({"error": "not_found"}, status=404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            path = unquote(urlparse(self.path).path)
            with state.lock:
                state.chatwoot_calls.append((path, body))
            if path.endswith("/contacts"):
                self._json({"source_id": "x"})
            elif path.endswith("/conversations"):
                self._json({"id": 7, "status": "open"})
            elif path.endswith("/messages"):
                self._json({"id": 99})
            else:
                self._json({"ok": True})

    return Handler


def _wait_until(predicate, timeout=8.0, step=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


class TestSmoke(unittest.TestCase):
    def test_ida_e_volta(self):
        state = _StubState()
        tiktok_port = _free_port()
        chatwoot_port = _free_port()
        bridge_port = _free_port()

        tiktok_server = ThreadingHTTPServer(
            ("127.0.0.1", tiktok_port), _make_stub_tiksocket(state, None)
        )
        chatwoot_server = ThreadingHTTPServer(
            ("127.0.0.1", chatwoot_port), _make_stub_chatwoot(state)
        )
        threading.Thread(target=tiktok_server.serve_forever, daemon=True).start()
        threading.Thread(target=chatwoot_server.serve_forever, daemon=True).start()

        config = _test_config(
            TIKSOCKET_URL=f"http://127.0.0.1:{tiktok_port}",
            CHATWOOT_URL=f"http://127.0.0.1:{chatwoot_port}",
            BRIDGE_HOST="127.0.0.1",
            BRIDGE_PORT=str(bridge_port),
            COMMENT_POLL_SECONDS="3600",
        )
        store = Store(config.sqlite_path)
        from app.chatwoot import ChatwootClient
        from app.tiksocket_client import TikSocketClient

        tiktok = TikSocketClient(config.tiksocket_url, config.tiksocket_token, config.tiktok_account)
        chatwoot = ChatwootClient(config.chatwoot_url, config.chatwoot_inbox_identifier)
        service = BridgeService(config, store, tiktok, chatwoot)
        http_server = BridgeHTTPServer(config, service).build_server()
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        threading.Thread(target=service.sse_loop, daemon=True).start()
        threading.Thread(target=service.comment_loop, daemon=True).start()
        try:
            # IDA: a DM do stub precisa chegar no Chatwoot falso.
            delivered = _wait_until(
                lambda: any(
                    call[0].endswith("/messages") and b"Oi, quero saber do curso" in call[1]
                    for call in state.chatwoot_calls
                ),
                timeout=10,
            )
            self.assertTrue(delivered, f"DM não chegou no Chatwoot: {state.chatwoot_calls}")
            self.assertTrue(store.was_delivered("dm", "m100"))

            # VOLTA: webhook assinado do Chatwoot precisa enviar no TikTok falso.
            payload = {
                "event": "message_created",
                "message_type": "outgoing",
                "private": False,
                "id": 55,
                "content": "Olá Maria, o curso está aberto!",
                "conversation": {
                    "id": 7,
                    "custom_attributes": {"tiktok_tipo": "dm", "tiktok_chat_id": "0:1:2:3"},
                },
            }
            body = json.dumps(payload).encode()
            ts = str(int(time.time()))
            signature = "sha256=" + hmac.new(
                b"segredo-teste", f"{ts}.".encode() + body, hashlib.sha256
            ).hexdigest()
            import urllib.request

            req = urllib.request.Request(
                f"http://127.0.0.1:{bridge_port}/webhook/chatwoot",
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Chatwoot-Timestamp": ts,
                    "X-Chatwoot-Signature": signature,
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            sent = _wait_until(
                lambda: any(
                    send.get("text") == "Olá Maria, o curso está aberto!"
                    and send.get("client_id") == "chatwoot-55"
                    for send in state.tiksocket_sends
                ),
                timeout=5,
            )
            self.assertTrue(sent, f"Resposta não chegou no TikTok: {state.tiksocket_sends}")

            # Webhook sem assinatura tem que ser recusado.
            bad = urllib.request.Request(
                f"http://127.0.0.1:{bridge_port}/webhook/chatwoot",
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(Exception):
                urllib.request.urlopen(bad, timeout=5)

            # Health e página de status respondem.
            with urllib.request.urlopen(
                f"http://127.0.0.1:{bridge_port}/health", timeout=5
            ) as resp:
                self.assertEqual(json.loads(resp.read()), {"status": "ok"})
            with urllib.request.urlopen(
                f"http://127.0.0.1:{bridge_port}/", timeout=5
            ) as resp:
                page = resp.read().decode()
                self.assertIn("TikTok", page)
                self.assertIn("Conectado", page)
        finally:
            service.stop()
            http_server.shutdown()
            http_server.server_close()
            tiktok_server.shutdown()
            tiktok_server.server_close()
            chatwoot_server.shutdown()
            chatwoot_server.server_close()


# ---------------------------------------------------------------------------
# Cadastro automático da caixa (POST /register-inbox)
# ---------------------------------------------------------------------------


def _post_json(port, path, payload, token=None, raw=None):
    import urllib.error
    import urllib.request

    body = raw if raw is not None else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=body, method="POST", headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


class TestRegisterInbox(unittest.TestCase):
    def _start_server(self, **overrides):
        overrides.setdefault("BRIDGE_STATUS_TOKEN", "token-status-teste")
        overrides.setdefault("BRIDGE_HOST", "127.0.0.1")
        port = _free_port()
        overrides.setdefault("BRIDGE_PORT", str(port))
        service, store, _, _ = _service(**overrides)
        http_server = BridgeHTTPServer(service.config, service).build_server()
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        self.addCleanup(http_server.shutdown)
        self.addCleanup(http_server.server_close)
        return service, store, port

    def test_cadastro_ok(self):
        service, store, port = self._start_server()
        status, body = _post_json(
            port,
            "/register-inbox",
            {
                "identifier": "LITE123",
                "secret": "segredo-lite",
                "webhook_url": "https://ponte.exemplo/webhook/chatwoot",
                "inbox_name": "TikTok Lite",
            },
            token="token-status-teste",
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        registered = store.registered_inbox()
        self.assertEqual(registered["identifier"], "LITE123")
        self.assertEqual(registered["secret"], "segredo-lite")
        self.assertEqual(registered["webhook_url"], "https://ponte.exemplo/webhook/chatwoot")
        self.assertEqual(registered["inbox_name"], "TikTok Lite")

    def test_sem_token_rejeitado(self):
        _, _, port = self._start_server()
        status, body = _post_json(
            port, "/register-inbox", {"identifier": "LITE123", "secret": "s"}
        )
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_token_errado_rejeitado(self):
        _, _, port = self._start_server()
        status, body = _post_json(
            port,
            "/register-inbox",
            {"identifier": "LITE123", "secret": "s"},
            token="token-errado",
        )
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_endpoint_desativado_sem_token_configurado(self):
        service, store, port = self._start_server(BRIDGE_STATUS_TOKEN="")
        status, body = _post_json(
            port,
            "/register-inbox",
            {"identifier": "LITE123", "secret": "s"},
            token="qualquer",
        )
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})
        self.assertIsNone(store.registered_inbox())

    def test_json_invalido(self):
        _, _, port = self._start_server()
        status, body = _post_json(
            port, "/register-inbox", None, token="token-status-teste", raw=b"nao-json"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "invalid_json"})

    def test_campos_faltando(self):
        _, _, port = self._start_server()
        status, body = _post_json(
            port, "/register-inbox", {"identifier": "LITE123"}, token="token-status-teste"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "missing_fields"})

    def test_config_sobe_sem_identifier_e_secret(self):
        config = Config(
            {
                "TIKSOCKET_TOKEN": "token-teste",
                "CHATWOOT_URL": "http://127.0.0.1:9",
                "BRIDGE_DATA_DIR": tempfile.mkdtemp(),
            }
        )
        self.assertEqual(config.chatwoot_inbox_identifier, "")
        self.assertEqual(config.chatwoot_webhook_secret, "")

    def test_env_tem_precedencia_sobre_cadastro(self):
        service, _, _, _ = _service()
        service.register_inbox("REGISTRADO", "segredo-registrado")
        self.assertEqual(service.effective_inbox_identifier(), "TESTE")
        self.assertEqual(service.effective_webhook_secret(), "segredo-teste")

    def test_dm_usa_a_caixa_cadastrada(self):
        service, store, tiktok, chatwoot = _service(
            CHATWOOT_INBOX_IDENTIFIER="", CHATWOOT_WEBHOOK_SECRET=""
        )
        chatwoot.ensure_conversation.return_value = 7
        chatwoot.create_message.return_value = {"id": 99}
        chat = {"id": "0:1:2:3", "name": "Maria"}
        message = {"id": "m200", "kind": "text", "text": "Oi", "from_me": False}
        # Sem caixa: aguarda, sem chamar o Chatwoot e sem marcar entregue.
        service.handle_dm_message(chat, message)
        chatwoot.ensure_contact.assert_not_called()
        self.assertFalse(store.was_delivered("dm", "m200"))
        # Depois do cadastro: a mesma DM é entregue.
        service.register_inbox("LITE123", "segredo-lite")
        self.assertEqual(service.effective_inbox_identifier(), "LITE123")
        service.handle_dm_message(chat, message)
        chatwoot.ensure_contact.assert_called_once()
        self.assertTrue(store.was_delivered("dm", "m200"))

    def test_alerta_desconexao_sem_caixa_nao_quebra(self):
        service, _, _, chatwoot = _service(
            CHATWOOT_INBOX_IDENTIFIER="", CHATWOOT_WEBHOOK_SECRET=""
        )
        service._disconnect_alert()
        chatwoot.ensure_contact.assert_not_called()
        self.assertTrue(service._disconnect_alert_sent)

    def test_cliente_chatwoot_resolve_identifier_dinamico(self):
        client = ChatwootClient("http://x", lambda: "DINAMICO")
        self.assertEqual(client._url("/contacts"), "http://x/public/api/v1/inboxes/DINAMICO/contacts")
        client.set_identifier_source("FIXO")
        self.assertEqual(client._url("/contacts"), "http://x/public/api/v1/inboxes/FIXO/contacts")


# ---------------------------------------------------------------------------
# Login em JSON para o Chatwoot (GET /login, POST /login/* com JSON,
# GET /login/screenshot com retry)
# ---------------------------------------------------------------------------


def _http(method, port, path, body=None, headers=None):
    """Pedido HTTP sem seguir redirect (para conferir o 303 do formulário)."""
    import http.client

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    result_headers = dict(resp.getheaders())
    status = resp.status
    conn.close()
    return status, result_headers, data


class TestLoginJson(unittest.TestCase):
    TOKEN = "token-status-teste"

    def _start_server(self, login_view=None, login_error=None):
        port = _free_port()
        service, _, tiktok, _ = _service(
            BRIDGE_STATUS_TOKEN=self.TOKEN,
            BRIDGE_HOST="127.0.0.1",
            BRIDGE_PORT=str(port),
        )
        if login_error is not None:
            tiktok.login_state.side_effect = Exception(login_error)
        else:
            tiktok.login_state.return_value = login_view or {
                "state": "qr",
                "status": "waiting_for_scan",
                "profile": {"username": "maria"},
                "qr": {
                    "url": "https://exemplo/qr",
                    "image": "data:image/png;base64,AAA",
                },
                "prompt": {
                    "title": "Verificação",
                    "lines": ["Confirme que é você"],
                    "buttons": [],
                    "needs_code": False,
                    "captcha": False,
                    "has_screenshot": False,
                },
            }
        http_server = BridgeHTTPServer(service.config, service).build_server()
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        self.addCleanup(http_server.shutdown)
        self.addCleanup(http_server.server_close)
        return service, tiktok, port

    def _get_json(self, port, path, token=True):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {self.TOKEN}"
        status, _, data = _http("GET", port, path, headers=headers)
        return status, json.loads(data)

    def _post_json_body(self, port, path, payload, token=True):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {self.TOKEN}"
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        status, _, data = _http("POST", port, path, body=body, headers=headers)
        return status, json.loads(data)

    def test_get_login_devolve_state_qr_prompt(self):
        _, _, port = self._start_server()
        status, body = self._get_json(port, f"/login?token={self.TOKEN}", token=False)
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "qr")
        self.assertEqual(body["status"], "waiting_for_scan")
        self.assertEqual(body["profile"], {"username": "maria"})
        self.assertEqual(body["qr"]["url"], "https://exemplo/qr")
        self.assertTrue(body["qr"]["image"].startswith("data:image/png;base64,"))
        # Em estado QR não há prompt: prompt velho não pode voltar
        # junto do QR (loop QR -> verify -> QR).
        self.assertEqual(body["prompt"], {"needs_code": False})
        self.assertNotIn("error", body)

    def test_get_login_aceita_bearer(self):
        _, _, port = self._start_server()
        status, body = self._get_json(port, "/login")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "qr")

    def test_get_login_sem_token_rejeitado(self):
        _, _, port = self._start_server()
        status, body = self._get_json(port, "/login", token=False)
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_get_login_token_errado_rejeitado(self):
        _, _, port = self._start_server()
        status, _, data = _http(
            "GET",
            port,
            "/login",
            headers={"Authorization": "Bearer token-errado"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(data), {"error": "unauthorized"})

    def test_get_login_inclui_erro_do_tiksocket(self):
        _, _, port = self._start_server(login_error="TikSocket fora do ar")
        status, body = self._get_json(port, "/login")
        self.assertEqual(status, 200)
        self.assertIn("TikSocket fora do ar", body["error"])
        self.assertEqual(body["qr"], {})
        self.assertEqual(body["prompt"], {"needs_code": False})

    def _verify_view(self):
        # Verificação real por código de 6 dígitos por e-mail: o TikSocket
        # não marca needs_code nesse caso; o estado "verify" é o sinal.
        return {
            "state": "verify",
            "status": "waiting_for_code",
            "profile": {},
            "qr": {},
            "prompt": {
                "title": "Verificação",
                "lines": ["Confirme que é você"],
                "buttons": [],
                "needs_code": False,
                "captcha": False,
                "has_screenshot": False,
            },
        }

    def test_get_login_verify_deriva_needs_code(self):
        _, _, port = self._start_server(login_view=self._verify_view())
        status, body = self._get_json(port, "/login")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "verify")
        self.assertTrue(body["prompt"]["needs_code"])

    def test_get_login_qr_nao_deriva_needs_code(self):
        _, _, port = self._start_server()
        status, body = self._get_json(port, "/login")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "qr")
        self.assertFalse(body["prompt"]["needs_code"])

    def test_pagina_status_verify_mostra_campo_codigo(self):
        _, _, port = self._start_server(login_view=self._verify_view())
        status, _, data = _http(
            "GET", port, f"/?token={self.TOKEN}", headers={}
        )
        self.assertEqual(status, 200)
        self.assertIn(b"/login/code", data)
        self.assertIn(b'name="code"', data)

    def test_verify_nao_mostra_qr_velho_nem_botao_pedir_qr(self):
        # Regressão gleicylene: depois de escanear, a página voltava a
        # mostrar o QR anterior junto da verificação; pedir/escanear
        # esse QR cancela o login em andamento no TikSocket.
        service, tiktok, port = self._start_server()
        tiktok.login_state.side_effect = [
            {"state": "qr", "status": "", "profile": {},
             "qr": {"url": "https://exemplo/qr",
                    "image": "data:image/png;base64,AAA"},
             "prompt": {}},
            self._verify_view(),
        ]
        service.login_display()  # guarda o QR da primeira consulta
        status, _, data = _http(
            "GET", port, f"/?token={self.TOKEN}", headers={})
        self.assertEqual(status, 200)
        self.assertIn(b"/login/code", data)
        self.assertNotIn(b"data:image/png;base64,AAA", data)
        self.assertNotIn(b"/login/qr", data)

    def test_pedir_qr_durante_verify_nao_cancela_verificacao(self):
        service, tiktok, _port = self._start_server(
            login_view=self._verify_view())
        with self.assertRaises(ValueError):
            service.request_new_qr()
        tiktok.request_qr.assert_not_called()

    def test_codigo_repetido_nao_reenvia_ao_tiksocket(self):
        service, tiktok, _port = self._start_server()
        service.submit_code("123456")
        service.submit_code("123 456")
        tiktok.submit_code.assert_called_once_with("123456")

    def test_pagina_status_qr_nao_mostra_campo_codigo(self):
        _, _, port = self._start_server()
        status, _, data = _http(
            "GET", port, f"/?token={self.TOKEN}", headers={}
        )
        self.assertEqual(status, 200)
        self.assertNotIn(b"/login/code", data)

    def test_pagina_status_atualiza_sozinha(self):
        # A página recarrega sozinha a cada 4 s, mas não enquanto algo
        # estiver sendo digitado (campo do código ou coordenadas).
        _, _, port = self._start_server()
        status, _, data = _http(
            "GET", port, f"/?token={self.TOKEN}", headers={}
        )
        self.assertEqual(status, 200)
        self.assertIn(b"setInterval", data)
        self.assertIn(b"4000", data)
        self.assertIn(b"document.activeElement", data)
        self.assertIn(b"Atualizar", data)

    def test_pagina_status_conectada_nao_atualiza_sozinha(self):
        view = {"state": "open", "status": "confirmed",
                "profile": {"username": "maria"}, "qr": {}, "prompt": {}}
        _, _, port = self._start_server(login_view=view)
        status, _, data = _http(
            "GET", port, f"/?token={self.TOKEN}", headers={}
        )
        self.assertEqual(status, 200)
        self.assertNotIn(b"setInterval", data)

    def test_post_qr_json(self):
        _, tiktok, port = self._start_server()
        status, body = self._post_json_body(port, "/login/qr", {})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        tiktok.request_qr.assert_called_once_with()

    def test_post_code_json(self):
        _, tiktok, port = self._start_server()
        status, body = self._post_json_body(port, "/login/code", {"code": "123456"})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        tiktok.submit_code.assert_called_once_with("123456")

    def test_post_code_json_sem_codigo(self):
        _, tiktok, port = self._start_server()
        status, body = self._post_json_body(port, "/login/code", {})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "missing_code"})
        tiktok.submit_code.assert_not_called()
        status, body = self._post_json_body(port, "/login/code", {"code": "   "})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "missing_code"})

    def test_post_tap_json_com_arraste(self):
        _, tiktok, port = self._start_server()
        status, body = self._post_json_body(
            port, "/login/tap", {"x": 0.3, "y": 0.5, "x2": 0.7, "y2": 0.5}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        tiktok.tap.assert_called_once_with(0.3, 0.5, 0.7, 0.5)

    def test_post_tap_json_so_toque(self):
        _, tiktok, port = self._start_server()
        status, body = self._post_json_body(port, "/login/tap", {"x": 0.3, "y": 0.5})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True})
        tiktok.tap.assert_called_once_with(0.3, 0.5)

    def test_post_tap_json_numero_invalido(self):
        _, tiktok, port = self._start_server()
        status, body = self._post_json_body(port, "/login/tap", {"x": "abc", "y": 0.5})
        self.assertEqual(status, 400)
        self.assertEqual(body, {"error": "invalid_numbers"})
        tiktok.tap.assert_not_called()

    def test_post_json_falha_no_tiksocket_da_502(self):
        _, tiktok, port = self._start_server()
        tiktok.request_qr.side_effect = Exception("TikSocket 500: Server got itself in trouble")
        status, body = self._post_json_body(port, "/login/qr", {})
        self.assertEqual(status, 502)
        self.assertIn("Server got itself in trouble", body["error"])

    def test_post_form_qr_mantem_redirect(self):
        _, tiktok, port = self._start_server()
        status, headers, _ = _http(
            "POST",
            port,
            f"/login/qr?token={self.TOKEN}",
            body=b"",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), f"/?token={self.TOKEN}")
        tiktok.request_qr.assert_called_once_with()

    def test_post_form_code_mantem_redirect(self):
        _, tiktok, port = self._start_server()
        status, headers, _ = _http(
            "POST",
            port,
            f"/login/code?token={self.TOKEN}",
            body=b"code=123456",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), f"/?token={self.TOKEN}")
        tiktok.submit_code.assert_called_once_with("123456")

    def test_get_acao_login_da_405_com_allow_post(self):
        # GET numa ação de login (refresh depois do clique, link
        # colado) é 405 claro com Allow: POST — com e sem o prefixo
        # /conta/<sessão>, nunca 404 nem a página de status.
        _, tiktok, port = self._start_server()
        for path in ("/login/email", "/login/code", "/login/tap",
                     "/login/press", "/login/qr",
                     "/conta/default/login/email",
                     "/conta/gleicylene/login/qr"):
            status, headers, data = _http(
                "GET", port, f"{path}?token={self.TOKEN}", headers={})
            self.assertEqual(status, 405, path)
            self.assertEqual(headers.get("Allow"), "POST", path)
            self.assertEqual(json.loads(data)["error"],
                             "method_not_allowed", path)
        tiktok.tap.assert_not_called()
        tiktok.press.assert_not_called()
        tiktok.submit_code.assert_not_called()
        tiktok.request_qr.assert_not_called()

    def test_post_form_lento_redireciona_rapido_e_acao_roda(self):
        # Ação lenta no TikSocket não pode segurar o formulário até o
        # proxy desistir ("Service is not reachable" na URL da ação):
        # o 303 volta logo e a ação termina em segundo plano.
        _, tiktok, port = self._start_server()
        finished = threading.Event()

        def slow_qr():
            time.sleep(0.8)
            finished.set()

        tiktok.request_qr.side_effect = slow_qr
        with mock.patch.object(server_module,
                               "_FORM_LOGIN_WAIT_SECONDS", 0.2):
            started = time.monotonic()
            status, headers, _ = _http(
                "POST",
                port,
                f"/login/qr?token={self.TOKEN}",
                body=b"",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            elapsed = time.monotonic() - started
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), f"/?token={self.TOKEN}")
        self.assertLess(elapsed, 0.7)
        self.assertFalse(finished.is_set())
        self.assertTrue(finished.wait(2))
        tiktok.request_qr.assert_called_once_with()

    def test_post_form_erro_rapido_continua_502(self):
        _, tiktok, port = self._start_server()
        tiktok.request_qr.side_effect = Exception("TikSocket fora do ar")
        status, _, data = _http(
            "POST",
            port,
            f"/login/qr?token={self.TOKEN}",
            body=b"",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(status, 502)
        self.assertIn(b"TikSocket fora do ar", data)

    def test_post_form_erro_tardio_vai_para_nota_do_worker(self):
        service, tiktok, port = self._start_server()

        def slow_failure():
            time.sleep(0.4)
            raise Exception("TikSocket demorou e falhou")

        tiktok.request_qr.side_effect = slow_failure
        with mock.patch.object(server_module,
                               "_FORM_LOGIN_WAIT_SECONDS", 0.1):
            status, headers, _ = _http(
                "POST",
                port,
                f"/login/qr?token={self.TOKEN}",
                body=b"",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        self.assertEqual(status, 303)
        self.assertEqual(headers.get("Location"), f"/?token={self.TOKEN}")
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if any("Erro tardio" in line
                   and "TikSocket demorou e falhou" in line
                   for line in service.recent_lines):
                break
            time.sleep(0.05)
        else:
            self.fail("erro tardio não foi registrado na nota do worker")

    def test_screenshot_falha_transitoria_tenta_de_novo_e_funciona(self):
        _, tiktok, port = self._start_server()
        tiktok.puzzle_screenshot.side_effect = [
            Exception("TikSocket 500: Server got itself in trouble"),
            b"\xff\xd8\xff\xe0fake-jpeg",
        ]
        status, headers, data = _http(
            "GET",
            port,
            "/login/screenshot",
            headers={"Authorization": f"Bearer {self.TOKEN}"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(data, b"\xff\xd8\xff\xe0fake-jpeg")
        self.assertEqual(tiktok.puzzle_screenshot.call_count, 2)

    def test_screenshot_falha_persistente_da_502(self):
        _, tiktok, port = self._start_server()
        tiktok.puzzle_screenshot.side_effect = Exception(
            "TikSocket 500: Server got itself in trouble"
        )
        status, _, data = _http(
            "GET",
            port,
            "/login/screenshot",
            headers={"Authorization": f"Bearer {self.TOKEN}"},
        )
        self.assertEqual(status, 502)
        body = json.loads(data)
        self.assertTrue(
            body["error"].startswith("screenshot_unavailable: "),
            f"erro sem o prefixo estável: {body}",
        )
        self.assertIn("Server got itself in trouble", body["error"])
        self.assertEqual(tiktok.puzzle_screenshot.call_count, 2)

    def test_screenshot_login_encerrado_da_404_sem_retry(self):
        _, tiktok, port = self._start_server()
        tiktok.puzzle_screenshot.side_effect = TikSocketError(
            409, "not_connected", "no login in progress")
        status, _, data = _http(
            "GET",
            port,
            "/login/screenshot",
            headers={"Authorization": f"Bearer {self.TOKEN}"},
        )
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(data)["error"],
                         "screenshot_unavailable")
        self.assertEqual(tiktok.puzzle_screenshot.call_count, 1)

    def test_screenshot_sem_token_rejeitado(self):
        _, _, port = self._start_server()
        status, _, data = _http("GET", port, "/login/screenshot")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(data), {"error": "unauthorized"})


class TestMigracaoMultiConta(unittest.TestCase):
    """Banco no formato antigo ganha o alicerce multi-conta sem perder
    dados e sem mudar o fluxo single-account."""

    MASTER = "ab" * 32  # hex de 32 bytes, como openssl rand -hex 32

    def _banco_antigo(self):
        import sqlite3

        path = os.path.join(tempfile.mkdtemp(), "bridge.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE delivered (kind TEXT NOT NULL, tiktok_id TEXT NOT NULL,
                chatwoot_message_id INTEGER, created_at TEXT NOT NULL,
                PRIMARY KEY (kind, tiktok_id));
            CREATE TABLE conversations (tiktok_chat_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL, display_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL);
            CREATE TABLE comment_conversations (
                tiktok_comment_id TEXT PRIMARY KEY, display_id INTEGER NOT NULL,
                post_id TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE display_map (display_id INTEGER PRIMARY KEY,
                source_id TEXT NOT NULL);
            CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO delivered VALUES ('dm', 'm1', 10, '2026-12-17 13:00:00');
            INSERT INTO conversations VALUES ('chat1', 'src1', 7,
                '2026-12-17 13:00:00');
            INSERT INTO state VALUES ('inbox_identifier', 'IDENT1');
            INSERT INTO state VALUES ('inbox_secret', 'segredo-da-caixa');
            INSERT INTO state VALUES ('inbox_name', 'tiktok');
            """
        )
        conn.commit()
        conn.close()
        return path

    def test_migra_preservando_dados_e_criando_padrao(self):
        import sqlite3

        path = self._banco_antigo()
        store = Store(path, account_session="default",
                      chatwoot_url="https://chatwoot.exemplo",
                      master_key=self.MASTER)
        # Fluxo atual intacto.
        self.assertTrue(store.was_delivered("dm", "m1"))
        self.assertEqual(store.get_conversation("chat1"), 7)
        self.assertEqual(store.registered_inbox()["identifier"], "IDENT1")
        store.close()

        conn = sqlite3.connect(path)
        tabelas = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for tabela in ("tiktok_accounts", "chatwoot_connections", "api_keys",
                       "webhook_endpoints", "events", "audit_logs"):
            self.assertIn(tabela, tabelas)
        conta = conn.execute(
            "SELECT id, session_name FROM tiktok_accounts").fetchall()
        self.assertEqual(len(conta), 1)
        conexao = conn.execute(
            "SELECT tiktok_account_id, base_url, inbox_identifier,"
            " secret_encrypted FROM chatwoot_connections").fetchall()
        self.assertEqual(len(conexao), 1)
        self.assertEqual(conexao[0][0], conta[0][0])
        self.assertEqual(conexao[0][1], "https://chatwoot.exemplo")
        self.assertEqual(conexao[0][2], "IDENT1")
        # Secret gravado criptografado, nunca em texto puro.
        self.assertNotIn("segredo-da-caixa", conexao[0][3])
        self.assertEqual(decrypt_secret(self.MASTER, conexao[0][3]),
                         "segredo-da-caixa")
        # Dados antigos ganharam account_id/connection_id padrão.
        self.assertEqual(
            conn.execute("SELECT account_id, connection_id FROM delivered")
            .fetchone(), (conta[0][0], 1))
        conn.close()

    def test_migracao_idempotente_e_sem_chave_mestra(self):
        path = self._banco_antigo()
        Store(path).close()
        store = Store(path)  # segunda abertura não duplica nada
        import sqlite3

        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM tiktok_accounts").fetchone()[0], 1)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM chatwoot_connections").fetchone()[0], 1)
        # Sem BRIDGE_MASTER_KEY, secret_encrypted fica NULL.
        self.assertIsNone(conn.execute(
            "SELECT secret_encrypted FROM chatwoot_connections")
            .fetchone()[0])
        conn.close()
        # Cadastro novo continua funcionando e espelha na conexão.
        store.save_registered_inbox("IDENT2", "outro-segredo", "", "tiktok")
        self.assertEqual(store.registered_inbox()["identifier"], "IDENT2")
        store.close()

    def test_criptografia_roundtrip_e_adulteracao(self):
        gravado = encrypt_secret(self.MASTER, "segredo")
        self.assertEqual(decrypt_secret(self.MASTER, gravado), "segredo")
        with self.assertRaises(ValueError):
            decrypt_secret("cd" * 32, gravado)
        adulterado = gravado[:-4] + "AAAA"
        with self.assertRaises(ValueError):
            decrypt_secret(self.MASTER, adulterado)


class TestApiV1(unittest.TestCase):
    STATUS = "status-token-teste"

    def _start(self):
        port = _free_port()
        service, store, tiktok, _ = _service(
            BRIDGE_STATUS_TOKEN=self.STATUS,
            BRIDGE_MASTER_KEY="ab" * 32,
            BRIDGE_HOST="127.0.0.1", BRIDGE_PORT=str(port))
        # Store do _service nao recebe master_key: recria com a chave.
        store.close()
        service.store = Store(service.config.sqlite_path,
                              master_key=service.config.bridge_master_key)
        http_server = BridgeHTTPServer(service.config, service).build_server()
        threading.Thread(target=http_server.serve_forever, daemon=True).start()
        self.addCleanup(http_server.shutdown)
        self.addCleanup(http_server.server_close)
        return service, tiktok, port

    def _req(self, port, method, path, payload=None, key=None, extra=None):
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        headers.update(extra or {})
        body = json.dumps(payload).encode() if payload is not None else None
        status, _, data = _http(method, port, path, body=body, headers=headers)
        return status, json.loads(data) if data else {}

    def _key(self, port, scopes):
        status, body = self._req(port, "POST", "/api/v1/api-keys",
                                 {"name": "teste", "scopes": scopes},
                                 key=self.STATUS)
        self.assertEqual(status, 201, body)
        return body["api_key"]

    def test_health_publico_e_sem_chave_401(self):
        _, _, port = self._start()
        status, body = self._req(port, "GET", "/api/v1/health")
        self.assertEqual((status, body["status"]), (200, "ok"))
        status, _ = self._req(port, "GET", "/api/v1/accounts")
        self.assertEqual(status, 401)

    def test_escopo_e_crud_contas_conexoes(self):
        _, _, port = self._start()
        reader = self._key(port, ["accounts:read"])
        status, _ = self._req(port, "POST", "/api/v1/accounts",
                              {"session_name": "loja2"}, key=reader)
        self.assertEqual(status, 403)
        admin = self._key(port, ["admin"])
        status, account = self._req(
            port, "POST", "/api/v1/accounts",
            {"name": "Loja 2", "session_name": "loja2"}, key=admin)
        self.assertEqual(status, 201, account)
        status, conn = self._req(
            port, "POST", "/api/v1/connections",
            {"tiktok_account_id": account["id"],
             "base_url": "https://chat.exemplo",
             "inbox_identifier": "IDENT", "secret": "segredo"},
            key=admin)
        self.assertEqual(status, 201, conn)
        self.assertTrue(conn["has_secret"])
        self.assertNotIn("secret", conn)
        self.assertNotIn("inbox_identifier", conn)
        status, body = self._req(port, "GET", "/api/v1/accounts", key=reader)
        self.assertEqual(len(body["data"]), 2)
        status, _ = self._req(port, "DELETE",
                              f"/api/v1/connections/{conn['id']}", key=admin)
        self.assertEqual(status, 200)

    def test_envio_idempotente_e_eventos(self):
        service, tiktok, port = self._start()
        tiktok.send_message.return_value = {"id": "m1"}
        key = self._key(port, ["messages:send", "events:read"])
        account_id = service.store.default_account_id
        extra = {"Idempotency-Key": "abc-123"}
        payload = {"chat_id": "chat1", "text": "oi"}
        status, first = self._req(
            port, "POST", f"/api/v1/accounts/{account_id}/messages",
            payload, key=key, extra=extra)
        self.assertEqual(status, 200, first)
        status, second = self._req(
            port, "POST", f"/api/v1/accounts/{account_id}/messages",
            payload, key=key, extra=extra)
        self.assertEqual(second, first)
        tiktok.send_message.assert_called_once()
        status, body = self._req(port, "GET",
                                 "/api/v1/events?type=message.sent", key=key)
        self.assertEqual(len(body["data"]), 1)

    def test_chave_revogada_nao_autentica(self):
        _, _, port = self._start()
        status, created = self._req(
            port, "POST", "/api/v1/api-keys",
            {"name": "x", "scopes": ["accounts:read"]}, key=self.STATUS)
        self._req(port, "DELETE", f"/api/v1/api-keys/{created['id']}",
                  key=self.STATUS)
        status, _ = self._req(port, "GET", "/api/v1/accounts",
                              key=created["api_key"])
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
