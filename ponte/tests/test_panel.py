"""Painel visual: login por cookie (token fora da URL), cards por
conta, nova conta, conta aberta, eventos e chaves de API."""

import http.client
import threading
import unittest
import urllib.parse

from test_multi_workers import MultiBase

from app import panel
from app.server import BridgeHTTPServer


class TestPainel(MultiBase):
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

    def call(self, method, path, form=None, headers=None):
        body = (urllib.parse.urlencode(form, doseq=True).encode()
                if form is not None else None)
        hdrs = dict(headers or {})
        if form is not None:
            hdrs.setdefault("Content-Type",
                            "application/x-www-form-urlencoded")
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=5)
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", "replace")
        out_headers = dict(resp.getheaders())
        conn.close()
        return resp.status, data, out_headers

    def login(self):
        status, _body, headers = self.call(
            "POST", "/painel/login", form={"token": "status-tok"})
        self.assertEqual(status, 303)
        cookie = headers["Set-Cookie"].split(";")[0]
        self.assertNotIn("status-tok", headers["Set-Cookie"])
        return {"Cookie": cookie}

    def test_sem_login_mostra_tela_de_token(self):
        status, body, _ = self.call("GET", "/painel")
        self.assertEqual(status, 401)
        self.assertIn("Entrar", body)
        status, body, _ = self.call(
            "POST", "/painel/login", form={"token": "errado"})
        self.assertEqual(status, 401)
        self.assertIn("Token não confere", body)

    def test_login_cookie_e_cards_das_contas(self):
        self.add_second_account()
        headers = self.login()
        status, body, _ = self.call("GET", "/painel", headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("default", body)
        self.assertIn("gleicylene", body)
        # Caixa dela mascarada; padrão sem caixa, sem herdar a dela.
        self.assertIn("nenhuma caixa cadastrada ainda", body)
        self.assertNotIn("inbox-dela", body)
        self.assertNotIn("status-tok", body)

    def test_cookie_abre_status_sem_token_na_url(self):
        self.add_second_account()
        headers = self.login()
        status, body, _ = self.call(
            "GET", "/conta/gleicylene/", headers=headers)
        self.assertEqual(status, 200)
        self.assertNotIn("token=status-tok", body)

    def test_nova_conta_e_conta_aberta_com_url_e_qr(self):
        headers = self.login()
        status, _body, resp_headers = self.call(
            "POST", "/painel/contas", form={"session_name": "nova"},
            headers=headers)
        self.assertEqual(status, 303)
        location = resp_headers["Location"]
        account = self.store.get_account_by_session("nova")
        self.assertIsNotNone(account)
        self.assertEqual(location, f"/painel/contas/{account['id']}")
        status, body, _ = self.call("GET", location, headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("/conta/nova", body)
        self.assertIn("Pedir QR", body)
        self.assertIn("Eventos recentes", body)
        # Duplicada e inválida dão erro claro, sem criar outra.
        status, body, _ = self.call(
            "POST", "/painel/contas", form={"session_name": "nova"},
            headers=headers)
        self.assertEqual(status, 409)
        status, _body, _ = self.call(
            "POST", "/painel/contas", form={"session_name": "a b"},
            headers=headers)
        self.assertEqual(status, 400)

    def test_eventos_e_chaves_criar_revogar(self):
        headers = self.login()
        self.store.create_event("message.sent", {"chat_id": "c1"},
                                account_id=1, status="delivered")
        status, body, _ = self.call(
            "GET", "/painel/eventos", headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("message.sent", body)
        status, body, _ = self.call(
            "POST", "/painel/chaves",
            form={"name": "integracao", "scopes": ["events:read"]},
            headers=headers)
        self.assertEqual(status, 201)
        self.assertIn("tbk_", body)
        keys = self.store.list_api_keys()
        self.assertEqual(len(keys), 1)
        status, _body, _ = self.call(
            "POST", f"/painel/chaves/{keys[0]['id']}/revogar",
            form={}, headers=headers)
        self.assertEqual(status, 303)
        self.assertIsNotNone(self.store.list_api_keys()[0]["revoked_at"])
        # Sem escopo não cria.
        status, _body, _ = self.call(
            "POST", "/painel/chaves", form={"name": "x"}, headers=headers)
        self.assertEqual(status, 400)

    def test_sair_limpa_cookie(self):
        headers = self.login()
        status, _body, resp_headers = self.call(
            "POST", "/painel/sair", form={}, headers=headers)
        self.assertEqual(status, 303)
        self.assertIn("Max-Age=0", resp_headers["Set-Cookie"])


if __name__ == "__main__":
    unittest.main()


class TestPainelAutoRefresh(unittest.TestCase):
    def _render(self, state):
        account = {"id": 1, "session_name": "gleicylene", "username": "",
                   "inbox_label": ""}
        view = {"state": state, "qr": {}, "prompt": {}}
        return panel.render_account(account, view, [], "https://x/conta/g")

    def test_conta_aguardando_login_atualiza_sozinha(self):
        body = self._render("qr")
        self.assertIn("setInterval", body)
        self.assertIn("4000", body)
        self.assertIn("document.activeElement", body)

    def test_verify_mostra_codigo_sem_pedir_qr(self):
        body = self._render("verify")
        self.assertIn("/login/code", body)
        self.assertNotIn("Pedir QR", body)

    def test_qr_mostra_pedir_qr_sem_campo_codigo(self):
        body = self._render("qr")
        self.assertIn("Pedir QR", body)
        self.assertNotIn("/login/code", body)

    def test_conta_conectada_nao_atualiza_sozinha(self):
        self.assertNotIn("setInterval", self._render("open"))
