"""Banco local da ponte (SQLite WAL, só stdlib).

Guarda o estado do fluxo atual single-account:
- o que já foi entregue no Chatwoot (anti-duplicata);
- o mapa conversa do TikTok -> conversa do Chatwoot;
- estado interno (ex.: primeira varredura de comentários já feita);
- o cadastro da caixa entregue pelo Chatwoot (POST /register-inbox).

E, desde a migração multi-conta, o alicerce da API/painel:
- tiktok_accounts / chatwoot_connections (conta e conexão padrão são
  criadas a partir do registro atual, sem tocar no fluxo em produção);
- api_keys (só o hash da chave), webhook_endpoints, events (outbox) e
  audit_logs;
- account_id/connection_id nas tabelas existentes, preenchidos com a
  conta/conexão padrão para os dados que já existiam.

A migração é idempotente e roda na abertura do banco: banco antigo
ganha tabelas/colunas novas sem perder linha nenhuma; banco novo já
nasce com tudo. O fluxo atual continua lendo o cadastro da caixa da
tabela state, exatamente como antes — a conexão padrão é um espelho.

Segredos de conexão: se BRIDGE_MASTER_KEY estiver definida, o secret
da caixa é gravado criptografado em chatwoot_connections
(secret_encrypted). Sem a chave, a coluna fica NULL e o secret segue
só na tabela state, como hoje. Nunca grave secret em texto puro nas
tabelas novas.
"""

import base64
import hashlib
import hmac
import os
import sqlite3
import threading
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS delivered (
    kind TEXT NOT NULL,
    tiktok_id TEXT NOT NULL,
    chatwoot_message_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, tiktok_id)
);
CREATE TABLE IF NOT EXISTS conversations (
    tiktok_chat_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    display_id INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comment_conversations (
    tiktok_comment_id TEXT PRIMARY KEY,
    display_id INTEGER NOT NULL,
    post_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS display_map (
    display_id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Tabelas do alicerce multi-conta/multi-conexão (API + painel).
_SCHEMA_MULTI = """
CREATE TABLE IF NOT EXISTS tiktok_accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    session_name TEXT NOT NULL UNIQUE DEFAULT 'default',
    status TEXT NOT NULL DEFAULT 'disconnected',
    proxy_url TEXT NOT NULL DEFAULT '',
    last_connected_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chatwoot_connections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tiktok_account_id INTEGER NOT NULL REFERENCES tiktok_accounts(id),
    name TEXT NOT NULL DEFAULT '',
    base_url TEXT NOT NULL DEFAULT '',
    inbox_identifier TEXT NOT NULL DEFAULT '',
    inbox_name TEXT NOT NULL DEFAULT '',
    webhook_url TEXT NOT NULL DEFAULT '',
    secret_encrypted TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_keys (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    key_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL DEFAULT '',
    last_used_at TEXT,
    revoked_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_endpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    connection_id INTEGER REFERENCES chatwoot_connections(id),
    url TEXT NOT NULL,
    secret_encrypted TEXT,
    events TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER REFERENCES tiktok_accounts(id),
    connection_id INTEGER REFERENCES chatwoot_connections(id),
    type TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_status_retry
    ON events (status, next_retry_at);
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""

# Tabelas antigas que ganham account_id/connection_id. As chaves
# primárias atuais ficam como estão neste PR (o fluxo single-account
# não muda); trocar para chave composta por conta é PR futuro, quando
# os workers multi-conta entrarem.
_TABLES_WITH_ACCOUNT = (
    "delivered",
    "conversations",
    "comment_conversations",
    "display_map",
)


class Store:
    def __init__(self, path, account_session="default", chatwoot_url="",
                 master_key=""):
        self._lock = threading.RLock()
        self._master_key = master_key or ""
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.executescript(_SCHEMA_MULTI)
            self._add_account_columns()
            self.default_account_id = self._ensure_default_account(
                account_session or "default")
            self.default_connection_id = self._ensure_default_connection(
                chatwoot_url or "")
            self._backfill_account_columns()
            self._conn.execute("PRAGMA user_version=1")
            self._conn.commit()

    # -- migração multi-conta -------------------------------------------

    def _columns(self, table):
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {row[1] for row in rows}

    def _add_account_columns(self):
        for table in _TABLES_WITH_ACCOUNT:
            columns = self._columns(table)
            if "account_id" not in columns:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN account_id INTEGER"
                    " REFERENCES tiktok_accounts(id)")
            if "connection_id" not in columns:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN connection_id INTEGER"
                    " REFERENCES chatwoot_connections(id)")

    def _ensure_default_account(self, session_name):
        row = self._conn.execute(
            "SELECT id FROM tiktok_accounts WHERE session_name = ?",
            (session_name,),
        ).fetchone()
        if row:
            return row[0]
        now = _now()
        cursor = self._conn.execute(
            "INSERT INTO tiktok_accounts"
            " (name, session_name, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("default", session_name, now, now),
        )
        return cursor.lastrowid

    def _ensure_default_connection(self, chatwoot_url):
        """Conexão padrão a partir do registro atual da caixa (state)."""
        row = self._conn.execute(
            "SELECT id FROM chatwoot_connections"
            " WHERE tiktok_account_id = ? ORDER BY id LIMIT 1",
            (self.default_account_id,),
        ).fetchone()
        registered = self.registered_inbox() or {}
        secret_encrypted = None
        if registered.get("secret") and self._master_key:
            secret_encrypted = encrypt_secret(
                self._master_key, registered["secret"])
        now = _now()
        if row:
            # Espelha o registro atual sem apagar o que já foi gravado:
            # campo vazio no registro não sobrescreve a conexão.
            self._conn.execute(
                "UPDATE chatwoot_connections SET"
                " base_url = CASE WHEN ? != '' THEN ? ELSE base_url END,"
                " inbox_identifier = CASE WHEN ? != '' THEN ?"
                "   ELSE inbox_identifier END,"
                " inbox_name = CASE WHEN ? != '' THEN ? ELSE inbox_name END,"
                " webhook_url = CASE WHEN ? != '' THEN ? ELSE webhook_url END,"
                " secret_encrypted = COALESCE(?, secret_encrypted),"
                " updated_at = ? WHERE id = ?",
                (chatwoot_url, chatwoot_url,
                 registered.get("identifier", ""),
                 registered.get("identifier", ""),
                 registered.get("inbox_name", ""),
                 registered.get("inbox_name", ""),
                 registered.get("webhook_url", ""),
                 registered.get("webhook_url", ""),
                 secret_encrypted, now, row[0]),
            )
            return row[0]
        cursor = self._conn.execute(
            "INSERT INTO chatwoot_connections"
            " (tiktok_account_id, name, base_url, inbox_identifier,"
            "  inbox_name, webhook_url, secret_encrypted,"
            "  created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.default_account_id, "default", chatwoot_url,
             registered.get("identifier", ""), registered.get("inbox_name", ""),
             registered.get("webhook_url", ""), secret_encrypted, now, now),
        )
        connection_id = cursor.lastrowid
        self._conn.execute(
            "INSERT INTO audit_logs (actor, action, entity_type, entity_id,"
            " details, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("system", "migration.multi_account", "chatwoot_connection",
             str(connection_id),
             "conta/conexao padrao criadas a partir do registro atual",
             now),
        )
        return connection_id

    def _backfill_account_columns(self):
        for table in _TABLES_WITH_ACCOUNT:
            self._conn.execute(
                f"UPDATE {table} SET account_id = ? WHERE account_id IS NULL",
                (self.default_account_id,))
            self._conn.execute(
                f"UPDATE {table} SET connection_id = ?"
                " WHERE connection_id IS NULL",
                (self.default_connection_id,))

    # -- fluxo atual ------------------------------------------------------

    def was_delivered(self, kind, tiktok_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM delivered WHERE kind = ? AND tiktok_id = ?",
                (kind, str(tiktok_id)),
            ).fetchone()
            return row is not None

    def mark_delivered(self, kind, tiktok_id, chatwoot_message_id=None,
                       account_id=None, connection_id=None):
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO delivered (kind, tiktok_id,"
                " chatwoot_message_id, created_at, account_id, connection_id)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (kind, str(tiktok_id), chatwoot_message_id, _now(),
                 account_id or self.default_account_id,
                 connection_id or self.default_connection_id),
            )
            self._conn.commit()

    def get_conversation(self, tiktok_chat_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT display_id FROM conversations WHERE tiktok_chat_id = ?",
                (str(tiktok_chat_id),),
            ).fetchone()
            return row[0] if row else None

    def save_conversation(self, tiktok_chat_id, source_id, display_id,
                          account_id=None, connection_id=None):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO conversations (tiktok_chat_id,"
                " source_id, display_id, updated_at, account_id,"
                " connection_id) VALUES (?, ?, ?, ?, ?, ?)",
                (str(tiktok_chat_id), source_id, display_id, _now(),
                 account_id or self.default_account_id,
                 connection_id or self.default_connection_id),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO display_map (display_id, source_id,"
                " account_id, connection_id) VALUES (?, ?, ?, ?)",
                (display_id, source_id,
                 account_id or self.default_account_id,
                 connection_id or self.default_connection_id),
            )
            self._conn.commit()

    def get_comment_conversation(self, tiktok_comment_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT display_id FROM comment_conversations"
                " WHERE tiktok_comment_id = ?",
                (str(tiktok_comment_id),),
            ).fetchone()
            return row[0] if row else None

    def save_comment_conversation(self, tiktok_comment_id, display_id, post_id,
                                  account_id=None, connection_id=None):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO comment_conversations"
                " (tiktok_comment_id, display_id, post_id, created_at,"
                "  account_id, connection_id) VALUES (?, ?, ?, ?, ?, ?)",
                (str(tiktok_comment_id), display_id, str(post_id), _now(),
                 account_id or self.default_account_id,
                 connection_id or self.default_connection_id),
            )
            self._conn.commit()

    def get_source_by_display(self, display_id):
        with self._lock:
            row = self._conn.execute(
                "SELECT source_id FROM display_map WHERE display_id = ?",
                (display_id,),
            ).fetchone()
            return row[0] if row else None

    def save_display_map(self, display_id, source_id,
                         account_id=None, connection_id=None):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO display_map (display_id, source_id,"
                " account_id, connection_id) VALUES (?, ?, ?, ?)",
                (display_id, source_id,
                 account_id or self.default_account_id,
                 connection_id or self.default_connection_id),
            )
            self._conn.commit()

    def get_state(self, key):
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM state WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None

    def set_state(self, key, value):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                (key, str(value)),
            )
            self._conn.commit()

    # -- caixa cadastrada via endpoint ------------------------------------

    def save_registered_inbox(self, identifier, secret, webhook_url=None,
                              inbox_name=None):
        """Guarda o cadastro da caixa (endpoint POST /register-inbox).

        Uma linha só: um novo cadastro substitui o anterior. As chaves
        ficam na tabela state, como o resto do estado interno, e são
        espelhadas na conexão padrão (secret criptografado, se houver
        BRIDGE_MASTER_KEY).
        """
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                ("inbox_identifier", str(identifier)),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                ("inbox_secret", str(secret)),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                ("inbox_webhook_url", str(webhook_url or "")),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                ("inbox_name", str(inbox_name or "")),
            )
            secret_encrypted = None
            if secret and self._master_key:
                secret_encrypted = encrypt_secret(self._master_key, str(secret))
            self._conn.execute(
                "UPDATE chatwoot_connections SET inbox_identifier = ?,"
                " inbox_name = ?, webhook_url = ?,"
                " secret_encrypted = COALESCE(?, secret_encrypted),"
                " updated_at = ? WHERE id = ?",
                (str(identifier), str(inbox_name or ""),
                 str(webhook_url or ""), secret_encrypted, _now(),
                 self.default_connection_id),
            )
            self._conn.commit()

    def registered_inbox(self):
        """Devolve o cadastro da caixa como dict, ou None se não há."""
        identifier = self.get_state("inbox_identifier")
        if not identifier:
            return None
        return {
            "identifier": identifier,
            "secret": self.get_state("inbox_secret") or "",
            "webhook_url": self.get_state("inbox_webhook_url") or "",
            "inbox_name": self.get_state("inbox_name") or "",
        }

    def close(self):
        with self._lock:
            self._conn.close()


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


# -- segredos criptografados (só stdlib) -----------------------------------
#
# Construção encrypt-then-MAC com HMAC-SHA256: HKDF deriva chaves
# separadas de cifra e de autenticação a partir da chave mestra; o
# fluxo de cifra é HMAC(contador) com nonce aleatório de 16 bytes.
# Formato gravado: "v1:" + base64url(nonce || ciphertext || tag).
# A chave mestra aceita hex de 64 caracteres (openssl rand -hex 32),
# base64 de 32 bytes, ou qualquer texto (derivado via SHA-256).


def _master_key_bytes(master_key):
    text = str(master_key).strip()
    try:
        raw = bytes.fromhex(text)
        if len(raw) == 32:
            return raw
    except ValueError:
        pass
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        if len(raw) == 32:
            return raw
    except Exception:  # noqa: BLE001 - cai para derivação por hash
        pass
    return hashlib.sha256(text.encode()).digest()


def _hkdf(master, info):
    prk = hmac.new(b"tiktok-bridge-master", master, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()


def _keystream(enc_key, nonce, length):
    blocks = []
    counter = 0
    produced = 0
    while produced < length:
        block = hmac.new(
            enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256
        ).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_secret(master_key, plaintext):
    master = _master_key_bytes(master_key)
    enc_key = _hkdf(master, b"enc")
    mac_key = _hkdf(master, b"mac")
    nonce = os.urandom(16)
    data = str(plaintext).encode()
    stream = _keystream(enc_key, nonce, len(data))
    ciphertext = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    return "v1:" + base64.urlsafe_b64encode(nonce + ciphertext + tag).decode()


def decrypt_secret(master_key, stored):
    if not stored or not str(stored).startswith("v1:"):
        raise ValueError("segredo em formato desconhecido")
    raw = base64.urlsafe_b64decode(str(stored)[3:])
    nonce, ciphertext, tag = raw[:16], raw[16:-32], raw[-32:]
    master = _master_key_bytes(master_key)
    mac_key = _hkdf(master, b"mac")
    expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("segredo adulterado ou chave mestra errada")
    enc_key = _hkdf(master, b"enc")
    stream = _keystream(enc_key, nonce, len(ciphertext))
    return bytes(a ^ b for a, b in zip(ciphertext, stream)).decode()
