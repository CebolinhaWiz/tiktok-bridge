"""Workers multi-conta: segunda conta loga e trabalha sem tocar na
primeira. Fakes de TikSocket/Chatwoot, sem rede."""

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api import Api
from app.config import Config
from app.server import BridgeHTTPServer, render_status_page
from app.store import Store
from app.workers import WorkerManager

MASTER = "ab" * 32


class FakeTikTok:
    def __init__(self, session):
        self.account = session
        self.sent = []
        self.codes = []
        self.qr_requests = 0
        self.taps = []
        self.presses = []

    def health(self):
        return {"ok": True}

    def login_state(self):
        return {"state": "qr", "status": "aguardando",
                "profile": {"username": self.account},
                "qr": {"image": "data:image/png;base64,QR"},
                "prompt": {}}

    def request_qr(self):
        self.qr_requests += 1
        return {"ok": True}

    def submit_code(self, code):
        self.codes.append(code)
        return {"ok": True}

    def puzzle_screenshot(self):
        return b"jpeg-" + self.account.encode()

    def tap(self, *coords):
        self.taps.append(coords)
        return {"ok": True}

    def press(self, index):
        self.presses.append(index)
        return {"ok": True}

    def send_message(self, chat_id, text, client_id):
        self.sent.append((chat_id, text))
        return {"ok": True}

    def reply_comment(self, post_id, comment_id, text):
        self.sent.append((comment_id, text))
        return {"ok": True}

    def events(self):
        return iter(())

    def notifications(self, kind="comment", count=30):
        return []

    def me(self):
        return {"profile": {"username": self.account}}


class FakeChatwoot:
    def __init__(self, base_url, identifier):
        self.base_url = base_url
        self.identifier = identifier
        self.messages = []
        self._next = 100

    def set_identifier_source(self, source):
        self._source = source

    @property
    def effective_identifier(self):
        return self._source() if hasattr(self, "_source") else self.identifier

    def ensure_contact(self, source_id, name, avatar_url=None,
                       custom_attributes=None):
        return {}

    def ensure_conversation(self, source_id, custom_attributes=None):
        self._next += 1
        return self._next

    def create_message(self, source_id, display_id, content, echo_id,
                       attachments=None):
        self.messages.append((source_id, display_id, content))
        return {"id": len(self.messages)}


def make_config(**extra):
    values = {
        "TIKSOCKET_TOKEN": "tok",
        "CHATWOOT_URL": "https://chat.exemplo",
        "BRIDGE_STATUS_TOKEN": "status-tok",
        "BRIDGE_MASTER_KEY": MASTER,
        "BRIDGE_MAX_ACCOUNTS": "2",
    }
    values.update(extra)
    return Config(values)


class MultiBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.config = make_config()
        self.store = Store(
            os.path.join(self.tmp.name, "bridge.db"),
            account_session="default",
            chatwoot_url=self.config.chatwoot_url,
            master_key=MASTER)
        self.tiktoks = {}
        self.chatwoots = []

        def tiktok_factory(session):
            fake = FakeTikTok(session)
            self.tiktoks[session] = fake
            return fake

        def chatwoot_factory(base_url, identifier):
            fake = FakeChatwoot(base_url, identifier)
            self.chatwoots.append(fake)
            return fake

        self.manager = WorkerManager(
            self.config, self.store, tiktok_factory=tiktok_factory,
            chatwoot_factory=chatwoot_factory, start_threads=False)
        self.manager.sync()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def add_second_account(self):
        account = self.store.create_account(
            {"name": "Gleicylene", "session_name": "gleicylene"})
        connection = self.store.create_connection({
            "tiktok_account_id": account["id"], "name": "caixa dela",
            "base_url": "https://chat-dela.exemplo",
            "inbox_identifier": "inbox-dela", "secret": "segredo-dela",
            "active": True})
        self.manager.sync()
        return account, connection


class TestWorkers(MultiBase):
    def test_segunda_conta_tem_worker_e_sessao_proprios(self):
        account, _ = self.add_second_account()
        default = self.manager.default_worker
        second = self.manager.get_worker(account["id"])
        self.assertIsNotNone(second)
        self.assertEqual(default.tiktok.account, "default")
        self.assertEqual(second.tiktok.account, "gleicylene")
        self.assertEqual(second.chatwoot.identifier, "inbox-dela")
        self.assertEqual(second.effective_webhook_secret(), "segredo-dela")

    def test_limite_de_contas_simultaneas(self):
        self.add_second_account()
        third = self.store.create_account({"session_name": "terceira"})
        self.manager.sync()
        self.assertIsNone(self.manager.get_worker(third["id"]))
        service, error = self.manager.ensure_worker(third["id"])
        self.assertIsNone(service)
        self.assertEqual(error, "account_limit_reached")
        # A padrão nunca perde a vaga.
        self.assertIsNotNone(self.manager.default_worker)

    def test_dm_isolada_por_conta(self):
        account, _ = self.add_second_account()
        chat = {"id": "chat1", "name": "Cliente"}
        message = {"id": "m1", "kind": "text", "text": "oi"}
        self.manager.default_worker.handle_dm_message(chat, dict(message))
        second = self.manager.get_worker(account["id"])
        # Sem caixa na padrão a DM aguarda; na segunda, entrega.
        self.store.save_registered_inbox("inbox-padrao", "segredo-padrao")
        self.manager.default_worker.handle_dm_message(chat, dict(message))
        second.handle_dm_message(chat, dict(message))
        # Mesmo chat/mensagem nas duas contas: entrega nas duas, sem
        # dedupe cruzado; repetir na mesma conta não duplica.
        second.handle_dm_message(chat, dict(message))
        self.assertEqual(len(second.chatwoot.messages), 1)
        self.assertEqual(
            self.manager.default_worker.counters["dm_recebida"], 1)
        self.assertEqual(second.counters["dm_recebida"], 1)

    def test_webhook_roteia_pela_conexao(self):
        account, connection = self.add_second_account()
        payload = {
            "event": "message_created", "message_type": "outgoing",
            "private": False, "id": 7, "content": "resposta dela",
            "conversation": {"id": 55, "custom_attributes": {
                "tiktok_tipo": "dm", "tiktok_chat_id": "chat9"}},
        }
        self.manager.handle_outbound(payload, connection_id=connection["id"])
        self.assertEqual(self.tiktoks["gleicylene"].sent,
                         [("chat9", "resposta dela")])
        self.assertEqual(self.tiktoks["default"].sent, [])
        secrets = dict(self.manager.webhook_secrets())
        self.assertEqual(secrets[connection["id"]], "segredo-dela")

    def test_register_inbox_segunda_conta_nao_sobrescreve_padrao(self):
        account, _ = self.add_second_account()
        self.store.save_registered_inbox("inbox-padrao", "segredo-padrao")
        result = self.manager.register_inbox(
            "inbox-nova-dela", "segredo-novo",
            account_id=account["id"])
        self.assertEqual(result["account_id"], account["id"])
        self.assertEqual(self.store.registered_inbox()["identifier"],
                         "inbox-padrao")
        second = self.manager.get_worker(account["id"])
        self.assertEqual(second.effective_inbox_identifier(),
                         "inbox-nova-dela")
        self.assertEqual(second.effective_webhook_secret(), "segredo-novo")

    def test_conta_sem_conexao_nao_herda_caixa_padrao(self):
        # Gleicylene criada, mas ainda sem caixa no Chatwoot: a página
        # dela não pode exibir o identifier da conta padrão.
        self.store.save_registered_inbox("inbox-padrao", "segredo-padrao")
        account = self.store.create_account(
            {"name": "Gleicylene", "session_name": "gleicylene"})
        self.manager.sync()
        second = self.manager.get_worker(account["id"])
        self.assertEqual(second.effective_inbox_identifier(), "")
        self.assertEqual(second.effective_webhook_secret(), "")
        self.assertFalse(second.has_inbox())
        page = render_status_page(
            second, {"state": "none"}, "?token=status-tok",
            base_path="/conta/gleicylene")
        self.assertIn("nenhuma caixa cadastrada ainda", page)
        self.assertNotIn("inbox-padrao", page)


class TestApiLoginSegundaConta(MultiBase):
    def setUp(self):
        super().setUp()
        self.api = Api(self.config, self.manager.default_worker,
                       self.manager)
        self.headers = {"Authorization": "Bearer status-tok"}

    def call(self, method, path, payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        return self.api.handle(method, path, {}, headers or self.headers,
                               body)

    def test_login_qr_codigo_e_envio_na_segunda_conta(self):
        account, _ = self.add_second_account()
        status, body = self.call(
            "GET", f"/api/v1/accounts/{account['id']}/login")
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "qr")
        self.assertTrue(body["qr"]["image"])
        status, _ = self.call(
            "POST", f"/api/v1/accounts/{account['id']}/login/qr", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.tiktoks["gleicylene"].qr_requests, 1)
        self.assertEqual(self.tiktoks["default"].qr_requests, 0)
        status, _ = self.call(
            "POST", f"/api/v1/accounts/{account['id']}/login/code",
            {"code": "123456"})
        self.assertEqual(status, 200)
        self.assertEqual(self.tiktoks["gleicylene"].codes, ["123456"])
        status, body = self.call(
            "POST", f"/api/v1/accounts/{account['id']}/messages",
            {"chat_id": "chat1", "text": "oi"},
            headers={**self.headers, "Idempotency-Key": "k1"})
        self.assertEqual(status, 200)
        self.assertEqual(self.tiktoks["gleicylene"].sent,
                         [("chat1", "oi")])
        self.assertEqual(self.tiktoks["default"].sent, [])

    def test_conta_acima_do_limite_409(self):
        self.add_second_account()
        third = self.store.create_account({"session_name": "terceira"})
        status, body = self.call(
            "GET", f"/api/v1/accounts/{third['id']}/login")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "account_limit_reached")


class TestUrlPorConta(MultiBase):
    """Prefixo /conta/<sessão>: a URL que a segunda pessoa coloca na
    caixa TikTok Lite dela (mesmo token global) roteia status, login
    e cadastro para a conta dela; sem prefixo, conta padrão."""

    def setUp(self):
        super().setUp()
        self.config.bridge_host = "127.0.0.1"
        self.config.bridge_port = 0
        self.httpd = BridgeHTTPServer(
            self.config, self.manager.default_worker,
            self.manager).build_server()
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever,
                         daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def call(self, method, path, payload=None, headers=None):
        body = json.dumps(payload).encode() if payload is not None else None
        hdrs = dict(headers or {})
        if payload is not None:
            hdrs.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=5)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = data.decode("utf-8", "replace")
        return resp.status, parsed

    def test_login_qr_codigo_screenshot_na_conta_do_prefixo(self):
        self.add_second_account()
        status, body = self.call(
            "GET", "/conta/gleicylene/login?token=status-tok")
        self.assertEqual(status, 200)
        self.assertEqual(body["profile"]["username"], "gleicylene")
        status, body = self.call("GET", "/login?token=status-tok")
        self.assertEqual(body["profile"]["username"], "default")

        status, _ = self.call(
            "POST", "/conta/gleicylene/login/qr?token=status-tok", {})
        self.assertEqual(status, 200)
        self.assertEqual(self.tiktoks["gleicylene"].qr_requests, 1)
        self.assertEqual(self.tiktoks["default"].qr_requests, 0)

        status, _ = self.call(
            "POST", "/conta/gleicylene/login/code?token=status-tok",
            {"code": "654321"})
        self.assertEqual(status, 200)
        self.assertEqual(self.tiktoks["gleicylene"].codes, ["654321"])
        self.assertEqual(self.tiktoks["default"].codes, [])

        status, body = self.call(
            "GET", "/conta/gleicylene/login/screenshot?token=status-tok")
        self.assertEqual(status, 200)
        self.assertEqual(body, "jpeg-gleicylene")

    def test_pagina_status_do_prefixo_mantem_prefixo_nos_forms(self):
        self.add_second_account()
        status, body = self.call(
            "GET", "/conta/gleicylene/?token=status-tok")
        self.assertEqual(status, 200)
        self.assertIn("/conta/gleicylene/login/qr", body)
        self.assertIn('href="/conta/gleicylene/?token=status-tok"', body)

    def test_register_inbox_pelo_prefixo_nao_sobrescreve_padrao(self):
        account, _ = self.add_second_account()
        self.store.save_registered_inbox("inbox-padrao", "segredo-padrao")
        status, body = self.call(
            "POST", "/conta/gleicylene/register-inbox",
            {"identifier": "inbox-nova-dela", "secret": "segredo-novo"},
            headers={"Authorization": "Bearer status-tok"})
        self.assertEqual(status, 200)
        self.assertEqual(body["account_id"], account["id"])
        self.assertEqual(self.store.registered_inbox()["identifier"],
                         "inbox-padrao")
        second = self.manager.get_worker(account["id"])
        self.assertEqual(second.effective_inbox_identifier(),
                         "inbox-nova-dela")

    def test_sessao_inexistente_erro_claro_sem_cair_na_padrao(self):
        self.add_second_account()
        self.store.save_registered_inbox("inbox-padrao", "segredo-padrao")
        for method, path, payload in (
                ("GET", "/conta/errada/login?token=status-tok", None),
                ("GET", "/conta/errada/?token=status-tok", None),
                ("POST", "/conta/errada/login/qr?token=status-tok", {}),
                ("POST", "/conta/errada/register-inbox",
                 {"identifier": "x", "secret": "y"}),
                ("POST", "/register-inbox?session_name=errada",
                 {"identifier": "x", "secret": "y"}),
                ("POST", "/conta/errada/webhook/chatwoot", {})):
            status, body = self.call(
                method, path, payload,
                headers={"Authorization": "Bearer status-tok"})
            self.assertEqual(status, 404, (method, path, body))
            self.assertEqual(body["error"], "account_not_found")
        # Nada foi cadastrado na padrão pelo caminho errado.
        self.assertEqual(self.store.registered_inbox()["identifier"],
                         "inbox-padrao")
        self.assertEqual(self.tiktoks["default"].qr_requests, 0)

    def test_sem_prefixo_continua_conta_padrao(self):
        self.add_second_account()
        status, body = self.call(
            "POST", "/register-inbox",
            {"identifier": "inbox-padrao", "secret": "segredo-padrao"},
            headers={"Authorization": "Bearer status-tok"})
        self.assertEqual(status, 200)
        self.assertEqual(body["account_id"],
                         self.store.default_account_id)
        self.assertEqual(self.store.registered_inbox()["identifier"],
                         "inbox-padrao")


class TestMigracaoChavesCompostas(unittest.TestCase):
    def test_banco_antigo_preserva_e_isola(self):
        tmp = tempfile.TemporaryDirectory()
        path = os.path.join(tmp.name, "old.db")
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE delivered (kind TEXT NOT NULL,
                tiktok_id TEXT NOT NULL, chatwoot_message_id INTEGER,
                created_at TEXT NOT NULL,
                PRIMARY KEY (kind, tiktok_id));
            CREATE TABLE conversations (tiktok_chat_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL, display_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL);
            CREATE TABLE comment_conversations (
                tiktok_comment_id TEXT PRIMARY KEY,
                display_id INTEGER NOT NULL, post_id TEXT NOT NULL,
                created_at TEXT NOT NULL);
            CREATE TABLE display_map (display_id INTEGER PRIMARY KEY,
                source_id TEXT NOT NULL);
            CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO delivered VALUES ('dm', 'm1', 1, '2026-01-01');
            INSERT INTO conversations VALUES ('c1', 's1', 10, '2026-01-01');
            INSERT INTO display_map VALUES (10, 's1');
        """)
        conn.commit()
        conn.close()
        store = Store(path, account_session="default",
                      chatwoot_url="https://chat.exemplo",
                      master_key=MASTER)
        try:
            self.assertTrue(store.was_delivered("dm", "m1"))
            self.assertEqual(store.get_conversation("c1"), 10)
            other = store.create_account({"session_name": "outra"})
            # Mesmo id em outra conta não é duplicata.
            self.assertFalse(
                store.was_delivered("dm", "m1", other["id"]))
            store.mark_delivered("dm", "m1", 2, account_id=other["id"],
                                 connection_id=store.default_connection_id)
            self.assertTrue(store.was_delivered("dm", "m1", other["id"]))
            self.assertEqual(store.get_source_by_display(
                10, connection_id=store.default_connection_id), "s1")
        finally:
            store.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
