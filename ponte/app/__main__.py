"""Ponto de entrada da ponte TikTok <-> Chatwoot.

Sobe três coisas:
- a escuta de DMs (SSE do TikSocket, com reconexão);
- o poll de comentários (a cada COMMENT_POLL_SECONDS);
- o servidor HTTP (webhook do Chatwoot + página de status).

Se a configuração estiver incompleta, o processo morre na hora e diz o
que falta. Se o TikSocket estiver fora do ar na largada, a ponte sobe
mesmo assim e fica tentando reconectar (o TikSocket pode subir depois).
"""

import logging
import sys

from .config import ConfigError, load_config
from .server import BridgeHTTPServer
from .store import Store
from .workers import WorkerManager


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"ERRO DE CONFIGURAÇÃO: {exc}", file=sys.stderr)
        sys.exit(2)
    logging.getLogger().setLevel(config.log_level)

    store = Store(
        config.sqlite_path,
        account_session=config.tiktok_account,
        chatwoot_url=config.chatwoot_url,
        master_key=config.bridge_master_key,
    )
    # Um worker por conta (sessão TikSocket + conexão Chatwoot
    # próprias), até BRIDGE_MAX_ACCOUNTS simultâneos. A conta padrão
    # mantém o fluxo legado; o supervisor reconcilia contas/conexões
    # criadas pela API sem reiniciar a ponte.
    manager = WorkerManager(config, store)
    manager.start()
    service = manager.default_worker

    try:
        service.tiktok.health()
        service.note("TikSocket respondeu ao health check.")
    except Exception as exc:  # noqa: BLE001 - sobe mesmo assim, o SSE tenta de novo
        service.note(f"TikSocket não respondeu na largada ({exc}); tentando reconectar.")

    BridgeHTTPServer(config, service, manager).start()


if __name__ == "__main__":
    main()
