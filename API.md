# REST API v1 da ponte TikTok

Base: `https://<host-da-ponte>/api/v1` — especificação em
`GET /api/v1/openapi.json`.

## Autenticação

`Authorization: Bearer <api_key>`. A chave aparece uma única vez na
criação; no banco fica só o hash. Escopos: `accounts:read`,
`accounts:write`, `connections:read`, `connections:write`,
`messages:send`, `events:read`, `admin`.

Primeira chave (bootstrap com o token de status):

```bash
curl -X POST https://<host>/api/v1/api-keys \
  -H "Authorization: Bearer <BRIDGE_STATUS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"name":"n8n","scopes":["messages:send","events:read"]}'
```

## Endpoints

| Método | Rota | Escopo |
|---|---|---|
| GET | `/health` | público |
| GET/POST | `/api-keys` | admin |
| DELETE | `/api-keys/{id}` | admin (revoga) |
| GET/POST | `/accounts` | accounts:read/write |
| GET/PATCH/DELETE | `/accounts/{id}` | accounts:read/write |
| POST | `/accounts/{id}/messages` | messages:send |
| GET | `/accounts/{id}/login` | accounts:write (estado + QR) |
| POST | `/accounts/{id}/login/qr` `/code` `/email` `/press` `/tap` | accounts:write |
| GET | `/accounts/{id}/login/screenshot` | accounts:write (base64) |
| GET/POST | `/connections` (`?account_id=`) | connections:read/write |
| GET/PATCH/DELETE | `/connections/{id}` | connections:read/write |
| POST | `/connections/{id}/test` | connections:read |
| GET | `/events` (`?account_id=&connection_id=&type=&status=&limit=`) | events:read |

Conta padrão e conexão padrão (as do fluxo atual) não podem ser
apagadas. Secret de conexão é só escrita: nunca volta na resposta
(`has_secret` indica se existe) e exige `BRIDGE_MASTER_KEY` definida
para ser gravado criptografado. `inbox_identifier` também não volta
inteiro (`has_inbox_identifier`).

## Enviar DM

```bash
curl -X POST https://<host>/api/v1/accounts/1/messages \
  -H "Authorization: Bearer <api_key>" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: pedido-123" \
  -d '{"chat_id":"<id-da-conversa>","text":"oi"}'
```

Repetir com a mesma `Idempotency-Key` devolve a mesma resposta sem
reenviar. O envio sai pela conta do `{id}` — cada conta tem sessão e
worker próprios.

## Segunda conta (workers multi-conta)

Até `BRIDGE_MAX_ACCOUNTS` contas (padrão 5) têm worker simultâneo;
acima disso, login/envio devolvem `409 account_limit_reached`.
`BRIDGE_MASTER_KEY` é obrigatória para gravar o secret da caixa das
contas extras. Fluxo para conectar outra pessoa sem derrubar a
conta padrão:

```bash
# 1) cria a conta (session_name é o nome da sessão no TikSocket)
curl -X POST https://<host>/api/v1/accounts \
  -H "Authorization: Bearer <api_key>" -H "Content-Type: application/json" \
  -d '{"name":"Gleicylene","session_name":"gleicylene"}'

# 2) cria a conexão com a caixa TikTok Lite dela no Chatwoot
curl -X POST https://<host>/api/v1/connections \
  -H "Authorization: Bearer <api_key>" -H "Content-Type: application/json" \
  -d '{"tiktok_account_id":2,"base_url":"https://<chatwoot>",
       "inbox_identifier":"<identifier>","secret":"<secret>"}'

# 3) login dela (QR na resposta; código se o TikTok pedir)
curl https://<host>/api/v1/accounts/2/login -H "Authorization: Bearer <api_key>"
curl -X POST https://<host>/api/v1/accounts/2/login/qr \
  -H "Authorization: Bearer <api_key>"
curl -X POST https://<host>/api/v1/accounts/2/login/code \
  -H "Authorization: Bearer <api_key>" -H "Content-Type: application/json" \
  -d '{"code":"123456"}'
```

Login exige escopo `accounts:write` (o QR é credencial). Também dá
para logar pela página de status com `?account_id=2`. O cadastro
automático da caixa aceita a conta indicada:
`POST /register-inbox?session_name=gleicylene` (ou `account_id` no
corpo) grava identifier/secret só na conexão dela, sem tocar na
caixa da conta padrão. DM/comentário de cada conta cai na conexão
dela, e a resposta do Chatwoot volta pela conta certa (roteamento
pelo secret que assinou o webhook + `tiktok_account_id` da conversa).

### URL por conta (caixa TikTok Lite da segunda pessoa)

Na caixa TikTok Lite dela, a URL da ponte leva o prefixo da sessão
dela, com o mesmo token de status:

```
https://<host-da-ponte>/conta/gleicylene
```

O prefixo `/conta/<session_name>` roteia página de status, login
(QR, código, screenshot) e o cadastro automático da caixa
(`POST /conta/gleicylene/register-inbox`) para aquela conta — é
assim que a ponte sabe qual caixa é dela, sem campo novo no
Chatwoot. A URL sem prefixo continua sendo a conta padrão. Sessão
inexistente no prefixo (ou indicada no cadastro) devolve
`404 account_not_found`: nunca cai na conta padrão em silêncio.

### Painel visual

`https://<host-da-ponte>/painel` — login pelo token de status uma vez
(cookie de sessão com HMAC do token; o token não vai na URL nem no
cookie). Telas: contas (card por conta com estado do TikTok, caixa
ligada ou "nenhuma caixa cadastrada ainda" e aviso de comentários
502), Nova conta, conta aberta (QR/código, URL por conta para copiar
e eventos recentes), eventos e chaves de API (criar com escopos —
mostrada uma vez — e revogar). A sessão do painel também abre a
página de status `/conta/<sessão>/` sem token na URL. Sem
`BRIDGE_STATUS_TOKEN` configurado o painel fica fechado.
