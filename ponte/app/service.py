"""Coração da ponte: liga os eventos do TikTok às conversas do Chatwoot.

Fluxos:
- DM chegando: SSE messages.upsert -> contato + conversa + mensagem no
  Chatwoot (API pública). Imagem recebida vai como anexo.
- Comentário chegando: poll a cada 5 min (notificações + varredura dos
  vídeos recentes). Cada comentário vira uma conversa própria, com o link
  do vídeo na primeira mensagem.
- Resposta saindo: webhook message_created do Chatwoot -> envia no TikTok.
  DM só aceita texto; resposta de comentário só aceita até 150 caracteres.

Regras de segurança do fluxo:
- mensagem só é marcada como entregue depois que o Chatwoot confirma;
- na primeira varredura, comentários antigos são marcados como vistos sem
  criar conversa (senão a primeira ligada inundaria o Chatwoot);
- a ponte nunca envia nada que a agente não tenha digitado, e nunca toca
  em curtir/seguir/postar.
"""

import hashlib
import logging
import threading
import time
import uuid
from collections import deque

COMMENT_MAX_CHARS = 150
STATUS_SOURCE_ID = "tiktok-status"
# O QR segurado por este tempo: cada consulta ao TikSocket pode devolver
# um QR novo e a página ficaria trocando o código na tela, sem tempo de
# escanear. Só troca antes disso se o TikTok disser que expirou, se um
# evento de QR novo chegar ou se pedir outro QR no botão.
QR_CACHE_SECONDS = 90

_FRIENDLY_ERRORS = {
    "request_pending": "a pessoa ainda não aceitou sua mensagem (só dá para mandar 1 mensagem até ela aceitar)",
    "rate_limited": "o TikTok pediu para esperar um pouco (limite de ritmo)",
    "logged_out": "a sessão do robô caiu — é preciso escanear o QR de novo na página de status",
    "captcha": "o TikTok pediu verificação — veja a página de status da ponte",
    "not_delivered": "o TikTok recusou a mensagem",
    "not_found": "não achei essa conversa/comentário no TikTok (pode ter sido apagado)",
    "changed": "o TikTok mudou a página e o robô quebrou — é preciso atualizar o TikSocket",
}


class BridgeService:
    """Worker de UMA conta TikTok ligada a UMA conexão Chatwoot.

    A conta padrão mantém o comportamento legado (caixa via env ou
    /register-inbox na tabela state); contas extras leem identifier e
    secret da própria conexão. Estado, dedupe e mapas são isolados
    por account_id/connection_id no banco.
    """

    def __init__(self, config, store, tiktok, chatwoot,
                 account_id=None, connection_id=None):
        self.config = config
        self.store = store
        self.tiktok = tiktok
        self.chatwoot = chatwoot
        self.account_id = account_id or store.default_account_id
        self.connection_id = connection_id or store.default_connection_id
        self.is_default = self.account_id == store.default_account_id
        self.log = logging.getLogger(f"ponte.conta{self.account_id}")
        self.connection = "desconhecido"
        self.last_error = ""
        self.last_dm_at = None
        self.last_comment_at = None
        self.last_send_at = None
        self.counters = {
            "dm_recebida": 0,
            "comentario_recebido": 0,
            "enviada": 0,
            "erro": 0,
        }
        self.recent_lines = deque(maxlen=100)
        self.last_qr = None
        self.last_prompt = None
        self._qr_cache = None
        self._qr_cache_at = 0.0
        # Ações de login mexem na MESMA página do TikTok: serializar
        # evita código/press/tap concorrentes digitando um sobre o outro.
        self._login_action_lock = threading.RLock()
        self._last_code_hash = ""
        self._last_code_at = 0.0
        self._stop = threading.Event()
        self._my_username = None
        self._disconnect_alert_sent = False
        self._comments_bootstrapped = (
            self.store.get_state(
                f"comments_bootstrapped:{self.account_id}") == "1"
            or (self.is_default
                and self.store.get_state("comments_bootstrapped") == "1")
        )
        self._block_words = [
            word.strip().lower()
            for word in (config.comment_block_words or "").split(",")
            if word.strip()
        ]

    # -- cadastro da caixa (endpoint /register-inbox) --------------------

    def _connection_raw(self):
        if self.is_default:
            return None
        connection = self.store.get_connection_raw(self.connection_id) or {}
        # Conta sem conexão própria nasce com o connection_id padrão
        # herdado; sem esta conferência ela exibiria (e usaria) a caixa
        # da conta padrão como se fosse dela.
        if connection.get("tiktok_account_id") != self.account_id:
            return {}
        return connection

    def effective_inbox_identifier(self):
        """Identifier da caixa desta conta. Padrão: env primeiro, senão o
        cadastro legado. Outras contas: o identifier da própria conexão."""
        if not self.is_default:
            return (self._connection_raw() or {}).get(
                "inbox_identifier") or ""
        if self.config.chatwoot_inbox_identifier:
            return self.config.chatwoot_inbox_identifier
        registered = self.store.registered_inbox()
        return (registered or {}).get("identifier") or ""

    def effective_webhook_secret(self):
        if not self.is_default:
            return (self._connection_raw() or {}).get("secret") or ""
        if self.config.chatwoot_webhook_secret:
            return self.config.chatwoot_webhook_secret
        registered = self.store.registered_inbox()
        return (registered or {}).get("secret") or ""

    def _source_id(self, kind, key):
        # Conta padrão mantém o formato histórico; extras ganham prefixo
        # para não colidir contato se duas contas caírem na mesma caixa.
        if self.is_default:
            return f"tiktok-{kind}-{key}"
        return f"tiktok{self.account_id}-{kind}-{key}"

    def _attrs(self, attrs):
        merged = dict(attrs)
        merged["tiktok_account_id"] = str(self.account_id)
        merged["tiktok_connection_id"] = str(self.connection_id)
        return merged

    def has_inbox(self):
        return bool(self.effective_inbox_identifier())

    def register_inbox(self, identifier, secret, webhook_url=None, inbox_name=None):
        """Grava o cadastro vindo do Chatwoot (POST /register-inbox)
        na conexão DESTA conta."""
        self.store.save_registered_inbox(
            identifier, secret, webhook_url, inbox_name,
            connection_id=None if self.is_default else self.connection_id)
        label = inbox_name or identifier
        self.note(f"Caixa cadastrada pelo Chatwoot: {label} (identifier {identifier})")

    # -- utilidades -----------------------------------------------------

    def note(self, message):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
        self.recent_lines.append(line)
        self.log.info(message)

    def stop(self):
        self._stop.set()

    @staticmethod
    def _now():
        return time.strftime("%Y-%m-%d %H:%M:%S")

    def _friendly_error(self, exc):
        code = getattr(exc, "code", "") or ""
        if code in _FRIENDLY_ERRORS:
            return _FRIENDLY_ERRORS[code]
        text = str(exc)[:200]
        return text or "erro desconhecido"

    # -- escuta de DMs (SSE) --------------------------------------------

    def sse_loop(self):
        backoff = 5
        while not self._stop.is_set():
            try:
                self.note("Conectando ao TikSocket (eventos)...")
                for event, payload in self.tiktok.events():
                    if self._stop.is_set():
                        return
                    backoff = 5
                    self.handle_event(event, payload)
                # O stream fechou sem erro: espera antes de reconectar.
                self.note(f"Stream de eventos fechou; reconectando em {backoff}s")
            except Exception as exc:  # noqa: BLE001 - reconectar sempre
                self.last_error = f"eventos: {exc}"
                self.note(f"Eventos do TikTok caíram ({exc}); tentando de novo em {backoff}s")
            self._stop.wait(backoff)
            backoff = min(backoff * 2, 60)

    def handle_event(self, event, payload):
        if event == "_connected":
            self.connection = "aberto"
            self.resync()
            return
        if event == "connection.update":
            connection = (payload or {}).get("connection", "")
            if connection:
                self.store.update_account_status(
                    self.account_id, str(connection))
            if connection == "open":
                self.connection = "aberto"
                self.last_error = ""
                self._disconnect_alert_sent = False
            elif connection == "close":
                self.connection = "fechado"
                self._disconnect_alert()
            elif connection:
                self.connection = str(connection)
            return
        if event == "qr":
            self.connection = "qr"
            self.last_prompt = None
            self.note("TikTok pediu novo login por QR — veja a página de status")
            return
        if event == "qr.status":
            return
        if event == "verify":
            self.connection = "verificacao"
            self.last_qr = None
            self._qr_cache = None
            self._qr_cache_at = 0.0
            self.last_prompt = payload if isinstance(payload, dict) else None
            self.note("TikTok pediu verificação — veja a página de status")
            return
        if event == "messages.upsert":
            chat = (payload or {}).get("chat") or {}
            for message in (payload or {}).get("messages") or []:
                self.handle_dm_message(chat, message)
            return
        # comments.upsert só existe para comentários feitos por nós mesmos.
        # Comentários de outras pessoas chegam pelo poll de 5 min.

    def resync(self):
        """Depois de (re)conectar, busca o que chegou enquanto estava fora."""
        try:
            chats = self.tiktok.chats()
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui listar as conversas para sincronizar: {exc}")
            return
        if not isinstance(chats, list):
            return
        for chat in chats:
            if not isinstance(chat, dict) or not chat.get("unread"):
                continue
            chat_id = chat.get("id")
            if not chat_id:
                continue
            try:
                messages = self.tiktok.messages(chat_id)
            except Exception as exc:  # noqa: BLE001
                self.note(f"Não consegui ler as mensagens de {chat_id}: {exc}")
                continue
            for message in messages or []:
                self.handle_dm_message(chat, message)

    # -- DM chegando ------------------------------------------------------

    def handle_dm_message(self, chat, message):
        if not isinstance(message, dict):
            return
        if message.get("from_me"):
            return
        msg_id = str(message.get("id") or message.get("server_id") or "")
        if not msg_id:
            return
        if self.store.was_delivered("dm", msg_id, self.account_id):
            return
        chat_id = str(chat.get("id") or message.get("chat_id") or "")
        if not chat_id:
            return
        kind = message.get("kind") or "text"
        text = (message.get("text") or "").strip()
        attachments = []
        if kind == "image" and message.get("image"):
            data = self._download_image(message.get("image"))
            if data:
                attachments.append(("imagem.jpg", "image/jpeg", data))
            if not text:
                text = "[imagem]"
        elif kind == "sticker":
            text = text or "[figurinha]"
        elif kind == "video_share":
            text = text or "[vídeo compartilhado]"
        elif kind == "unsupported":
            text = text or "[mensagem não suportada pelo robô]"
        if not text and not attachments:
            return
        if not self.has_inbox():
            # Sem caixa cadastrada (nem env, nem endpoint): aguarda. Não
            # marca como entregue — tenta de novo na próxima sincronização.
            self.note(f"DM {msg_id} aguardando: nenhuma caixa cadastrada ainda")
            return
        peer = chat.get("name") or "TikTok"
        source_id = self._source_id("chat", chat_id)
        try:
            self.chatwoot.ensure_contact(
                source_id,
                str(peer),
                avatar_url=chat.get("avatar") or None,
                custom_attributes={
                    "tiktok_chat_id": chat_id,
                    "tiktok_username": str(chat.get("name") or ""),
                },
            )
            display_id = self.store.get_conversation(
                chat_id, self.account_id)
            if not display_id:
                display_id = self.chatwoot.ensure_conversation(
                    source_id, self._attrs(
                        {"tiktok_tipo": "dm", "tiktok_chat_id": chat_id})
                )
                if display_id:
                    self.store.save_conversation(
                        chat_id, source_id, display_id,
                        account_id=self.account_id,
                        connection_id=self.connection_id)
            if not display_id:
                self.note(f"Não consegui abrir a conversa no Chatwoot (chat {chat_id})")
                return
            created = self.chatwoot.create_message(
                source_id,
                display_id,
                text,
                echo_id=f"tiktok-dm-{msg_id}",
                attachments=attachments or None,
            )
            chatwoot_id = created.get("id") if isinstance(created, dict) else None
            self.store.mark_delivered(
                "dm", msg_id, chatwoot_id, account_id=self.account_id,
                connection_id=self.connection_id)
            self.counters["dm_recebida"] += 1
            self.last_dm_at = self._now()
            self.note(f"DM entregue no Chatwoot (chat {chat_id}, msg {msg_id})")
        except Exception as exc:  # noqa: BLE001 - tenta de novo na próxima sincronização
            self.counters["erro"] += 1
            self.last_error = str(exc)
            self.note(f"Falha ao entregar DM {msg_id}: {exc}")

    def _download_image(self, url):
        try:
            return self.tiktok.download(url)
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui baixar a imagem da DM ({url}): {exc}")
            return None

    # -- comentários (poll de 5 min) --------------------------------------

    def comment_loop(self):
        while not self._stop.is_set():
            try:
                self.poll_comments()
            except Exception as exc:  # noqa: BLE001
                self.note(f"Falha no poll de comentários: {exc}")
            self._stop.wait(self.config.comment_poll_seconds)

    def poll_comments(self):
        seen_posts = set()
        try:
            notices = self.tiktok.notifications(kind="comment", count=30)
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui ler as notificações de comentário: {exc}")
            notices = []
        if isinstance(notices, list):
            for notice in notices:
                if not isinstance(notice, dict):
                    continue
                post_id = notice.get("post_id")
                if post_id:
                    self._deliver_post_comments(post_id, None, seen_posts)
        try:
            username = self._my_username or self._fetch_my_username()
            if username:
                posts = self.tiktok.user_posts(username, limit=5)
                if isinstance(posts, list):
                    for post in posts:
                        if not isinstance(post, dict):
                            continue
                        post_id = post.get("id")
                        if post_id:
                            self._deliver_post_comments(
                                post_id, post.get("url"), seen_posts
                            )
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui varrer os vídeos recentes: {exc}")
        if not self._comments_bootstrapped:
            self._comments_bootstrapped = True
            self.store.set_state(
                f"comments_bootstrapped:{self.account_id}", "1")
            self.note("Primeira varredura de comentários concluída (antigos ignorados)")

    def _fetch_my_username(self):
        try:
            me = self.tiktok.me()
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui descobrir o usuário do TikTok: {exc}")
            return None
        profile = me.get("profile") if isinstance(me, dict) else None
        username = profile.get("username") if isinstance(profile, dict) else None
        if username:
            self._my_username = username
        return username

    def _deliver_post_comments(self, post_id, post_url, seen_posts):
        post_key = str(post_id)
        if post_key in seen_posts:
            return
        seen_posts.add(post_key)
        try:
            comments = self.tiktok.post_comments(post_id, limit=50)
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui ler os comentários do vídeo {post_id}: {exc}")
            return
        if not isinstance(comments, list):
            return
        if post_url is None:
            try:
                post = self.tiktok.post(post_id)
                if isinstance(post, dict):
                    post_url = post.get("url")
            except Exception:  # noqa: BLE001
                post_url = None
        for comment in comments:
            self.handle_comment(comment, post_id, post_url)

    def _is_blocked(self, text):
        lowered = text.lower()
        return any(word in lowered for word in self._block_words)

    def handle_comment(self, comment, post_id, post_url):
        if not isinstance(comment, dict):
            return
        comment_id = str(comment.get("id") or "")
        if not comment_id:
            return
        if self.store.was_delivered("comment", comment_id, self.account_id):
            return
        text = (comment.get("text") or "").strip()
        if not text:
            return
        if not self._comments_bootstrapped:
            # Primeira varredura: marca como visto sem criar conversa.
            self.store.mark_delivered(
                "comment", comment_id, None, account_id=self.account_id,
                connection_id=self.connection_id)
            return
        if self._is_blocked(text):
            self.store.mark_delivered(
                "comment", comment_id, None, account_id=self.account_id,
                connection_id=self.connection_id)
            self.note(f"Comentário {comment_id} ignorado (palavra bloqueada)")
            return
        if not self.has_inbox():
            # Sem caixa cadastrada: aguarda, sem marcar como entregue.
            self.note(f"Comentário {comment_id} aguardando: nenhuma caixa cadastrada ainda")
            return
        username = (comment.get("author") or "").strip()
        nickname = (comment.get("author_nickname") or "").strip()
        display_name = f"@{username}" if username else (nickname or "TikTok")
        source_id = (self._source_id("user", username) if username
                     else self._source_id("user", "desconhecido"))
        try:
            self.chatwoot.ensure_contact(
                source_id,
                display_name,
                custom_attributes={
                    "tiktok_username": username,
                    "tiktok_user_id": username,
                },
            )
            display_id = self.store.get_comment_conversation(
                comment_id, self.account_id)
            if not display_id:
                display_id = self.chatwoot.ensure_conversation(
                    source_id,
                    self._attrs({
                        "tiktok_tipo": "comentario",
                        "tiktok_post_id": str(post_id),
                        "tiktok_post_url": post_url or "",
                        "tiktok_comment_id": comment_id,
                    }),
                )
                if display_id:
                    self.store.save_comment_conversation(
                        comment_id, display_id, post_id,
                        account_id=self.account_id,
                        connection_id=self.connection_id)
                    self.store.save_display_map(
                        display_id, source_id,
                        account_id=self.account_id,
                        connection_id=self.connection_id)
            if not display_id:
                self.note(f"Não consegui abrir a conversa do comentário {comment_id}")
                return
            content = f"{text}\n\nVídeo: {post_url}" if post_url else text
            created = self.chatwoot.create_message(
                source_id, display_id, content, echo_id=f"tiktok-comment-{comment_id}"
            )
            chatwoot_id = created.get("id") if isinstance(created, dict) else None
            self.store.mark_delivered(
                "comment", comment_id, chatwoot_id,
                account_id=self.account_id,
                connection_id=self.connection_id)
            self.counters["comentario_recebido"] += 1
            self.last_comment_at = self._now()
            self.note(f"Comentário entregue no Chatwoot ({comment_id})")
        except Exception as exc:  # noqa: BLE001 - tenta de novo no próximo poll
            self.counters["erro"] += 1
            self.last_error = str(exc)
            self.note(f"Falha ao entregar comentário {comment_id}: {exc}")

    # -- resposta saindo (webhook do Chatwoot) -----------------------------

    def handle_outbound(self, payload):
        """Recebe o payload do webhook message_created do Chatwoot.

        Só reage a mensagem de saída, não privada, de conversa TikTok.
        """
        if not isinstance(payload, dict):
            return
        if payload.get("event") != "message_created":
            return
        if payload.get("message_type") != "outgoing":
            return
        if payload.get("private"):
            return
        conversation = payload.get("conversation") or {}
        attrs = conversation.get("custom_attributes") or {}
        tipo = attrs.get("tiktok_tipo")
        if tipo not in ("dm", "comentario"):
            return
        content = (payload.get("content") or "").strip()
        message_id = payload.get("id")
        display_id = conversation.get("id")
        if tipo == "dm":
            self._send_dm(display_id, attrs.get("tiktok_chat_id"), content, payload, message_id)
        else:
            self._reply_comment(
                display_id,
                attrs.get("tiktok_post_id"),
                attrs.get("tiktok_comment_id"),
                content,
                message_id,
            )

    def _send_dm(self, display_id, chat_id, content, payload, message_id):
        if not chat_id:
            return
        attachments = payload.get("attachments") or []
        if not content and attachments:
            self._notify_agent(
                display_id,
                "O anexo não foi enviado: a DM do TikTok só aceita texto. "
                "Escreva a mensagem em texto para enviar.",
            )
            return
        if not content:
            return
        try:
            self.tiktok.send_message(chat_id, content, client_id=f"chatwoot-{message_id}")
            self.counters["enviada"] += 1
            self.last_send_at = self._now()
            self.note(f"Resposta enviada no TikTok (chat {chat_id})")
        except Exception as exc:  # noqa: BLE001
            self.counters["erro"] += 1
            self.last_error = str(exc)
            self._notify_agent(
                display_id,
                f"Não consegui enviar no TikTok: {self._friendly_error(exc)}",
            )

    def _reply_comment(self, display_id, post_id, comment_id, content, message_id):
        if not post_id or not comment_id:
            return
        if len(content) > COMMENT_MAX_CHARS:
            self._notify_agent(
                display_id,
                f"Sua resposta tinha {len(content)} caracteres e não foi enviada: "
                f"o TikTok só aceita até {COMMENT_MAX_CHARS} caracteres na resposta "
                "de comentário. Resuma e envie de novo.",
            )
            return
        if not content:
            return
        try:
            self.tiktok.reply_comment(post_id, comment_id, content)
            self.counters["enviada"] += 1
            self.last_send_at = self._now()
            self.note(f"Resposta de comentário enviada no TikTok ({comment_id})")
        except Exception as exc:  # noqa: BLE001
            self.counters["erro"] += 1
            self.last_error = str(exc)
            self._notify_agent(
                display_id,
                f"Não consegui responder o comentário no TikTok: {self._friendly_error(exc)}",
            )

    def _notify_agent(self, display_id, text):
        """Cria uma mensagem de entrada na conversa para a agente ver."""
        if not display_id:
            self.note(f"Aviso não entregue (sem conversa): {text}")
            return
        source_id = self.store.get_source_by_display(
            display_id, connection_id=self.connection_id)
        if not source_id:
            self.note(f"Aviso não entregue (sem contato p/ conversa {display_id}): {text}")
            return
        try:
            self.chatwoot.create_message(
                source_id,
                display_id,
                text,
                echo_id=f"ponte-aviso-{uuid.uuid4().hex[:12]}",
            )
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui avisar a agente na conversa {display_id}: {exc}")

    # -- sessão caiu: avisa a equipe dentro do Chatwoot --------------------

    def _disconnect_alert(self):
        if self._disconnect_alert_sent:
            return
        self._disconnect_alert_sent = True
        if not self.has_inbox():
            self.note("Sessão do TikTok caiu, mas não há caixa cadastrada para avisar")
            return
        self.note("Sessão do TikTok caiu — avisando a equipe no Chatwoot")
        try:
            status_source = (STATUS_SOURCE_ID if self.is_default
                             else self._source_id("status", "status"))
            self.chatwoot.ensure_contact(status_source, "TikTok — status")
            display_id = self.chatwoot.ensure_conversation(
                status_source, self._attrs({"tiktok_tipo": "status"})
            )
            if display_id:
                self.chatwoot.create_message(
                    status_source,
                    display_id,
                    "O robô do TikTok desconectou. Abra a página de status da ponte "
                    "e escaneie o QR de novo com o celular.",
                    echo_id=f"ponte-status-{int(time.time())}",
                )
        except Exception as exc:  # noqa: BLE001
            self.note(f"Não consegui avisar a desconexão no Chatwoot: {exc}")

    # -- página de status ---------------------------------------------------

    def login_display(self):
        """Estado atual do login para a página de status.

        O estado do TikSocket é autoritativo: em "verify" não existe QR
        válido para escanear e em "qr" não existe prompt de código.
        Antes, qr/prompt antigos eram reinjetados com setdefault, então
        a página mostrava QR velho junto da verificação (e campo de
        código junto do QR); escanear/pedir QR nesse ponto cancela o
        login em andamento no TikSocket e cria o loop QR->verify->QR.
        """
        try:
            raw_view = self.tiktok.login_state()
        except Exception as exc:  # noqa: BLE001
            return {"error": str(exc), "state": "", "qr": {}, "prompt": {}}
        if not isinstance(raw_view, dict):
            return {"error": "resposta inesperada do TikSocket",
                    "state": "", "qr": {}, "prompt": {}}
        view = dict(raw_view)
        state = str(view.get("state") or "")
        if state == "open":
            self.connection = "aberto"
        elif state == "qr":
            self.connection = "qr"
        elif state in ("verify", "verificacao"):
            self.connection = "verificacao"
            state = "verify"
            view["state"] = state
        if state == "qr":
            self.last_prompt = None
            view["prompt"] = {}
            # Segura o mesmo QR por QR_CACHE_SECONDS: cada consulta ao
            # TikSocket pode devolver um QR novo e a página ficaria
            # trocando o código na tela, sem tempo de escanear.
            now = time.time()
            fresh_qr = view.get("qr") or {}
            if self._qr_cache and now - self._qr_cache_at < QR_CACHE_SECONDS:
                view["qr"] = self._qr_cache
            elif fresh_qr.get("image"):
                self._qr_cache = fresh_qr
                self._qr_cache_at = now
            self.last_qr = view.get("qr") or None
        elif state == "verify":
            self.last_qr = None
            self._qr_cache = None
            self._qr_cache_at = 0.0
            view["qr"] = {}
            if view.get("prompt"):
                self.last_prompt = view.get("prompt")
            else:
                view["prompt"] = self.last_prompt or {}
        else:
            self.last_qr = None
            self.last_prompt = None
            self._qr_cache = None
            self._qr_cache_at = 0.0
            view["qr"] = {}
            view["prompt"] = {}
        return view

    def submit_code(self, code):
        """Envia o código uma única vez por janela curta.

        O formulário responde antes de a ação terminar (proxy), então
        clique repetido/auto-refresh/Chatwoot podem reenviar o mesmo
        código enquanto o TikSocket ainda digita na página. Reenvio
        idêntico em 30 s é ignorado; ações diferentes serializam.
        """
        normalized = "".join(str(code or "").split())
        digest = hashlib.sha256(normalized.encode()).hexdigest()
        with self._login_action_lock:
            now = time.time()
            if (digest == self._last_code_hash
                    and now - self._last_code_at < 30):
                self.note("Código de verificação repetido ignorado "
                          "(já enviado há poucos segundos)")
                return {"ok": True, "deduplicated": True}
            result = self.tiktok.submit_code(normalized)
            self._last_code_hash = digest
            self._last_code_at = time.time()
            return result

    def press_login_button(self, index):
        with self._login_action_lock:
            return self.tiktok.press(int(index))

    def tap_login(self, *coords):
        with self._login_action_lock:
            return self.tiktok.tap(*coords)

    def tap_email_option(self):
        """Toca na opção "Email" da janela de verificação do TikTok, para
        ele enviar o código por email. Quando o TikTok lista os botões,
        clica o Email pelo número (não erra quando o modal muda de lugar);
        quando não lista — o caso comum nessa janela — toca na posição
        onde o Email aparece (0.50, 0.55, a mesma do painel do Chatwoot)."""
        with self._login_action_lock:
            view = self.login_display()
            prompt = view.get("prompt") or {}
            for pos, button in enumerate(prompt.get("buttons") or []):
                label = str(button.get("label") or "").strip().lower()
                if "email" in label:
                    index = button.get("i")
                    self.tiktok.press(
                        int(index) if index is not None else pos)
                    return
            self.tiktok.tap(0.5, 0.55)

    def request_new_qr(self):
        """Pede um QR novo, exceto durante a verificação.

        No TikSocket, request_qr cancela o login em andamento. Pedir QR
        enquanto o TikTok espera o código mata a verificação e volta
        para um QR novo — o loop relatado. Nesse estado, recusar com
        mensagem clara e manter a página no campo de código.
        """
        with self._login_action_lock:
            view = self.login_display()
            if view.get("state") == "verify":
                raise ValueError(
                    "verificação em andamento: envie o código recebido; "
                    "pedir outro QR agora cancela esta verificação")
            self._qr_cache = None
            self._qr_cache_at = 0.0
            self.last_qr = None
            self.last_prompt = None
            self._last_code_hash = ""
            self._last_code_at = 0.0
            return self.tiktok.request_qr()
