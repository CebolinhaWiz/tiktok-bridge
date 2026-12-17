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
reenviar. Hoje só a conta da sessão ativa (`TIKTOK_ACCOUNT`) envia;
conta cadastrada sem worker devolve `409 account_not_connected` até os
workers multi-conta entrarem.
