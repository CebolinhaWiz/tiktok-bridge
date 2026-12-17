# TikTok no Chatwoot — ponte (robô com login por QR)

Ler e responder DMs e comentários do TikTok dentro do Chatwoot, igual ao
WhatsApp. Sem API oficial do TikTok, sem app de desenvolvedor, sem
autorização de aplicativo. O robô entra na conta com QR code (a senha
nunca é guardada em lugar nenhum) e a ponte leva as mensagens para o
Chatwoot e traz as respostas de volta.

> **Atenção:** automação viola os termos do TikTok. A conta pode ser
> limitada. Comece com volume baixo e observe. Veja os riscos no plano
> (`../tiktok-robot-plano.md`).

## Como funciona

```
TikTok (site, conta dela)
   │  Chromium via Playwright (login por QR, sessão criptografada)
   ▼
┌──────────────────────────────┐
│ TikSocket (container)        │  porta 8787, só na rede interna
│  - REST + SSE                │  TIKSOCKET_TOKEN + TIKSOCKET_KEY
│  - volume /data (sessão)     │
└──────────────┬───────────────┘
               │  SSE messages.upsert / verify / connection.update
               │  REST: ler chats, enviar, comentários
               ▼
┌──────────────────────────────┐
│ Ponte (container Python)     │  SQLite: mensagens já entregues
│  - mapa TikTok <-> Chatwoot  │  página de status + QR de relogin
│  - anti-duplicata            │  poll de comentários (5 min)
└──────┬───────────────┬───────┘
       │ POST API pública      │ recebe webhook message_created
       ▼                       ▼
  Chatwoot (caixa "TikTok" tipo API, conta 1)
```

- **DM chegando:** o TikSocket verifica a caixa a cada 25 s. Cada mensagem
  nova vira uma mensagem numa conversa do Chatwoot com o contato do TikTok.
  Imagem recebida vai como anexo.
- **Comentário chegando:** a cada 5 min a ponte varre as notificações e os
  vídeos recentes. Cada comentário vira **uma conversa própria**, com o
  texto do comentário e o link do vídeo.
- **Resposta saindo:** a agente responde no Chatwoot e o webhook
  `message_created` da caixa API entrega a resposta na ponte, que envia
  pelo TikSocket.

## Limites (não dá para contornar — são do TikTok web)

- DM de saída: **só texto**. Imagem, áudio e arquivo não são enviados.
- Resposta de comentário: **no máximo 150 caracteres**. Se passar, a ponte
  não envia e avisa a agente dentro da própria conversa.
- Quem nunca falou com a conta só recebe **1 mensagem** até aceitar.
- DM chega em até ~25 s; comentário em até ~5 min. Nada é instantâneo.
- Se a sessão cair ou aparecer captcha, alguém precisa relogar pelo QR
  (a ponte avisa numa conversa "TikTok — status" dentro do Chatwoot).

## Deploy

Três jeitos de subir, um arquivo para cada cenário — a ponte é a mesma,
muda só quem expõe o HTTPS:

| Cenário | Arquivo | HTTPS |
|---|---|---|
| **EasyPanel** (serviço Compose) | `docker-compose.easypanel.yml` | Traefik do EasyPanel: domínio na tela do painel apontando para o serviço `ponte`, porta 8080 |
| VPS Docker genérica | `docker-compose.vps.yml` + `Caddyfile` | Caddy próprio, portas 80/443 |
| Swarm/Portainer atual | `docker-compose.yml` | Labels Traefik da stack |

No EasyPanel: projeto → New Service → Compose, fonte Git neste repo com
o arquivo `docker-compose.easypanel.yml` (ou cole o YAML inline),
preencha as variáveis do `.env.example` em Environment, Deploy, e em
Domains adicione o domínio para o serviço `ponte` na porta 8080 com
HTTPS. Sem Caddy e sem portas publicadas: o TikSocket fica só na rede
interna.

## Deploy (stack separada no Portainer)

Stack **separada** só do TikTok, no padrão da stack do Chatwoot
(versão 3.7, rede `minha_rede` externa, placement no manager, limite
de 1 CPU / 1024M por serviço, labels Traefik com `letsencryptresolver`
e middleware `sslheader`). Não vai dentro da stack do Chatwoot: um
erro no redeploy desta stack não derruba o Chatwoot em produção.

Como é stack Swarm, ela **não constrói imagens** — os serviços usam
as imagens prontas no GHCR, publicadas pelo workflow
`.github/workflows/build-images.yml` a cada push (tags: `latest` na
main, nome da branch e `sha-<sha>` para rollback). O passo a passo
completo, com os nomes exatos dos botões do Portainer, está no
[`DEPLOY.md`](sandbox://workspace/chatwoot-kanban/tiktok-bridge/DEPLOY.md).

## Arquivos

| Arquivo | O que é |
|---|---|
| `docker-compose.yml` | Os dois serviços (TikSocket + ponte), stack Swarm separada |
| `docker-compose.easypanel.yml` | Mesmos serviços para EasyPanel (Compose, domínio pelo painel) |
| `docker-compose.vps.yml` + `Caddyfile` | Mesmos serviços para VPS Docker genérica, HTTPS pelo Caddy |
| `tiksocket/Dockerfile` | Imagem do TikSocket 0.2.0 (commit fixado) |
| `ponte/Dockerfile` | Imagem da ponte (Python 3.12, só stdlib) |
| `ponte/app/` | Código da ponte |
| `ponte/tests/test_ponte.py` | Testes (unitários + fumaça com serviços falsos) |
| `.github/workflows/build-images.yml` | Constrói as imagens e publica no GHCR a cada push |
| `.env.example` | Variáveis — referência para preencher na tela da stack |
| `DEPLOY.md` | Passo a passo do deploy no Portainer |
| `COMO-USAR.md` | Para ela: relogar, captcha, limites, desligar |
| `API.md` | REST API v1: chaves, contas, conexões, envio, eventos |

## Código da ponte (`ponte/app/`)

| Arquivo | O que faz |
|---|---|
| `config.py` | Lê as variáveis de ambiente; morre se faltar obrigatória |
| `tiksocket_client.py` | REST + SSE do TikSocket (formas conferidas no código 0.2.0) |
| `chatwoot.py` | API pública do Chatwoot (contato, conversa, mensagem, anexo) |
| `store.py` | SQLite: entregues, mapas de conversa, estado |
| `service.py` | Os fluxos (DM, comentário, saída, alerta de desconexão) |
| `server.py` | HTTP: webhook do Chatwoot (HMAC), página de status, login, painel |
| `panel.py` | Painel visual `/painel` (login por cookie, contas, eventos, chaves) |
| `__main__.py` | Sobe os três fios (SSE, poll de comentários, HTTP) |

Só biblioteca padrão do Python — nenhuma dependência para instalar.

## Testes

```bash
cd ponte
python3 -m unittest discover -s tests -v
```

15 testes, incluindo um teste de fumaça que sobe um TikSocket falso e um
Chatwoot falso em localhost e prova a ida (DM pelo SSE chega no Chatwoot)
e a volta (webhook assinado envia no TikTok), além de recusar webhook sem
assinatura. Verificado em 2026-12-08: 15/15 passaram.

## Correções ao plano da fase 1 (achadas lendo o código real)

1. `Comment.author` é só o nome de usuário (texto), não um objeto — o
   contato do comentarista usa `tiktok-user-<username>`.
2. As listas do TikSocket vêm embrulhadas: `{"chats": [...]}`, `{"messages":
   [...]}`, `{"notifications": [...]}`, `{"comments": [...]}`, `{"posts":
   [...]}`.
3. O SSE manda cada quadro como `data: {"account", "event", "data"}` —
   não há linhas `event:`.
4. O login devolve `{"state", "status", "profile", "qr": {"url", "image":
   "data:..."}}` — a imagem do QR já vem como data URL pronta.
5. O TikSocket não tem tag `v0.2.0` no GitHub — a imagem fixa o commit
   `2d5425c1dee543fe805fbc5488579fec5c3421c6` (pyproject diz 0.2.0).
6. O Chatwoot devolve `message_created` para a própria ponte também
   (toda mensagem de entrada criada por ela). A ponte ignora tudo que
   não for saída não-privada — não há loop.

## O que NÃO foi testado aqui (falta o login dela)

- Login por QR de verdade, DM real, comentário real, captcha real.
- Subida no servidor dela (sem Docker neste ambiente — os Dockerfiles
  foram revisados, não construídos; o build real acontece no GitHub
  Actions, ver o workflow).

Próximo passo: subir o código no GitHub (o workflow publica as
imagens), criar a stack no Portainer e fazer o primeiro login por QR
com ela presente (~10 min com o celular). Veja o `DEPLOY.md`.
