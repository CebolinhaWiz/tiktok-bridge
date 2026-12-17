"""Supervisor dos workers multi-conta.

Cada conta TikTok cadastrada ganha um BridgeService próprio, com:
- cliente TikSocket na sessão da conta (session_name) — login QR/código
  de uma conta não toca na sessão da outra;
- cliente Chatwoot da conexão ativa da conta (base_url + identifier);
- threads próprias de SSE (DMs) e poll de comentários.

A conta padrão sempre entra primeiro e mantém o fluxo legado. Contas
acima de BRIDGE_MAX_ACCOUNTS ficam cadastradas sem worker (aguardando
vaga) — cada sessão é um navegador no TikSocket, o limite protege a
VPS. O supervisor reconcilia a cada poucos segundos: conta/conexão
criada, editada, desativada ou apagada pela API reflete sem reiniciar
a ponte. Mudança de sessão/conexão reinicia só o worker daquela conta.
"""

import hashlib
import logging
import threading

from .chatwoot import ChatwootClient
from .service import BridgeService
from .tiksocket_client import TikSocketClient

SYNC_SECONDS = 10


class WorkerManager:
    def __init__(self, config, store, tiktok_factory=None,
                 chatwoot_factory=None, start_threads=True):
        self.config = config
        self.store = store
        self.log = logging.getLogger("ponte.workers")
        self._tiktok_factory = tiktok_factory or (
            lambda session: TikSocketClient(
                config.tiksocket_url, config.tiksocket_token, session))
        self._chatwoot_factory = chatwoot_factory or (
            lambda base_url, identifier: ChatwootClient(
                base_url, identifier))
        self._start_threads = start_threads
        self._workers = {}  # account_id -> {"service", "signature"}
        self._lock = threading.RLock()
        self._stop = threading.Event()

    # -- ciclo de vida ---------------------------------------------------

    def start(self):
        self.sync()
        if self._start_threads:
            threading.Thread(target=self._supervise, name="workers",
                             daemon=True).start()

    def stop_all(self):
        self._stop.set()
        with self._lock:
            for entry in self._workers.values():
                entry["service"].stop()
            self._workers.clear()

    def _supervise(self):
        while not self._stop.wait(SYNC_SECONDS):
            try:
                self.sync()
            except Exception as exc:  # noqa: BLE001 - supervisor não morre
                self.log.warning("Falha ao reconciliar workers: %s", exc)

    def _eligible_accounts(self):
        accounts = self.store.list_accounts()
        accounts.sort(key=lambda a: (
            a["id"] != self.store.default_account_id, a["id"]))
        return accounts[: self.config.bridge_max_accounts]

    @staticmethod
    def _signature(account, connection):
        raw = "|".join([
            account["session_name"],
            str((connection or {}).get("id") or ""),
            (connection or {}).get("base_url") or "",
            (connection or {}).get("inbox_identifier") or "",
            hashlib.sha256(
                ((connection or {}).get("secret") or "").encode()
            ).hexdigest(),
        ])
        return hashlib.sha256(raw.encode()).hexdigest()

    def sync(self):
        """Sobe/derruba/reinicia workers para refletir o banco."""
        with self._lock:
            eligible = {a["id"]: a for a in self._eligible_accounts()}
            for account_id in list(self._workers):
                if account_id not in eligible:
                    self._workers.pop(account_id)["service"].stop()
                    self.log.info(
                        "Worker da conta %s parado (sem vaga ou apagada)",
                        account_id)
            for account_id, account in eligible.items():
                connection = self.store.active_connection_for_account(
                    account_id)
                signature = self._signature(account, connection)
                current = self._workers.get(account_id)
                if current and current["signature"] == signature:
                    continue
                if current:
                    current["service"].stop()
                service = self._build_service(account, connection)
                self._workers[account_id] = {
                    "service": service, "signature": signature}
                if self._start_threads:
                    threading.Thread(
                        target=service.sse_loop,
                        name=f"sse-{account_id}", daemon=True).start()
                    threading.Thread(
                        target=service.comment_loop,
                        name=f"comentarios-{account_id}",
                        daemon=True).start()
                service.note(
                    f"Worker da conta {account['session_name']} ativo"
                    f" (conta {account_id}, conexão"
                    f" {(connection or {}).get('id')})")

    def _build_service(self, account, connection):
        is_default = account["id"] == self.store.default_account_id
        tiktok = self._tiktok_factory(account["session_name"])
        if is_default:
            chatwoot = self._chatwoot_factory(
                self.config.chatwoot_url,
                self.config.chatwoot_inbox_identifier)
        else:
            chatwoot = self._chatwoot_factory(
                (connection or {}).get("base_url")
                or self.config.chatwoot_url,
                (connection or {}).get("inbox_identifier") or "")
        service = BridgeService(
            self.config, self.store, tiktok, chatwoot,
            account_id=account["id"],
            connection_id=(connection or {}).get("id")
            or self.store.default_connection_id)
        if is_default and hasattr(chatwoot, "set_identifier_source"):
            chatwoot.set_identifier_source(
                service.effective_inbox_identifier)
        return service

    # -- acesso ------------------------------------------------------------

    @property
    def default_worker(self):
        self.sync()
        entry = self._workers.get(self.store.default_account_id)
        return entry["service"] if entry else None

    def get_worker(self, account_id):
        with self._lock:
            entry = self._workers.get(account_id)
            return entry["service"] if entry else None

    def worker_active(self, account_id):
        return self.get_worker(account_id) is not None

    def ensure_worker(self, account_id):
        """Devolve (service, erro). erro='account_limit_reached' quando a
        conta existe mas está acima do limite de workers simultâneos."""
        self.sync()
        service = self.get_worker(account_id)
        if service:
            return service, None
        if not self.store.get_account(account_id):
            return None, "not_found"
        return None, "account_limit_reached"

    # -- cadastro de caixa por conta ---------------------------------------

    def register_inbox(self, identifier, secret, webhook_url=None,
                       inbox_name=None, account_id=None, session_name=None):
        """POST /register-inbox roteado: sem conta indicada, é a padrão
        (legado). Com account_id/session_name (ou prefixo
        /conta/<sessão> na URL), grava na conexão daquela conta
        (criando uma ativa se ainda não houver) sem tocar na caixa da
        conta padrão. Conta indicada inexistente levanta LookupError:
        sessão digitada errada nunca cai na padrão em silêncio."""
        account = None
        if account_id:
            try:
                account = self.store.get_account(int(account_id))
            except (TypeError, ValueError):
                account = None
            if account is None:
                raise LookupError(account_id)
        elif session_name:
            account = self.store.get_account_by_session(session_name)
            if account is None:
                raise LookupError(session_name)
        if account is None or account["id"] == self.store.default_account_id:
            service = self.default_worker
            service.register_inbox(identifier, secret, webhook_url,
                                   inbox_name)
            return {"account_id": self.store.default_account_id,
                    "connection_id": self.store.default_connection_id}
        connection = self.store.active_connection_for_account(account["id"])
        if connection is None:
            created = self.store.create_connection({
                "tiktok_account_id": account["id"],
                "name": inbox_name or account["session_name"],
                "base_url": self.config.chatwoot_url,
                "active": True,
            })
            connection = self.store.get_connection_raw(created["id"])
        # save_registered_inbox exige BRIDGE_MASTER_KEY fora da padrão:
        # sem ela o secret da segunda caixa não tem onde morar seguro.
        self.store.save_registered_inbox(
            identifier, secret, webhook_url, inbox_name,
            connection_id=connection["id"])
        self.store.audit("chatwoot", "inbox.registered",
                         "chatwoot_connection", connection["id"],
                         f"conta {account['id']}")
        self.sync()  # reinicia o worker já com identifier/secret novos
        return {"account_id": account["id"],
                "connection_id": connection["id"]}

    # -- webhook de saída ----------------------------------------------------

    def webhook_secrets(self):
        """[(connection_id, secret)] de todas as conexões ativas, mais o
        secret legado da conta padrão. O servidor confere a assinatura
        contra cada um e roteia para o worker dono do secret."""
        out = []
        seen = set()
        for connection in self.store.list_active_connections_raw():
            secret = connection.get("secret") or ""
            if secret and secret not in seen:
                seen.add(secret)
                out.append((connection["id"], secret))
        default = self.get_worker(self.store.default_account_id)
        legacy = default.effective_webhook_secret() if default else ""
        if legacy and legacy not in seen:
            out.append((self.store.default_connection_id, legacy))
        return out

    def handle_outbound(self, payload, connection_id=None):
        """Roteia a resposta do Chatwoot para a conta certa: primeiro
        pelo tiktok_account_id gravado na conversa, senão pela conexão
        dona do secret que assinou o webhook, senão a padrão."""
        attrs = ((payload or {}).get("conversation") or {}).get(
            "custom_attributes") or {}
        account_id = attrs.get("tiktok_account_id")
        if account_id and str(account_id).isdigit():
            service = self.get_worker(int(account_id))
            if service:
                service.handle_outbound(payload)
                return
        if connection_id:
            with self._lock:
                for entry in self._workers.values():
                    if entry["service"].connection_id == connection_id:
                        entry["service"].handle_outbound(payload)
                        return
        service = self.default_worker
        if service:
            service.handle_outbound(payload)
