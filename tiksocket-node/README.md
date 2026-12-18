# TikSocket Node

Serviço Node/Playwright que assume o login do TikTok mantendo o
contrato HTTP que a ponte Python já usa (`/health`, `/api/events`,
`/api/accounts/:name/login|login/qr|login/code|login/press|login/tap|login/screenshot|me|logout|chats|chats/:id/messages`).

## Por quê

O login Python remendado perdia a página durante a verificação por
código e reabria a tela de login por cima do diálogo, então o código
certo nunca chegava ao TikTok. Aqui:

- uma página viva por login, do QR até concluir; `submit_code` nunca
  navega nem reabre login;
- código só é enviado se o campo existir na página viva, com o valor
  conferido dígito a dígito antes do clique;
- botão de enviar escolhido por rótulo exato, nunca "Resend";
- página morta vira estado `closed` tratável (409), não loop;
- sessão (`storageState`) criptografada em `/data/<conta>/state-node.bin`
  com a mesma `TIKSOCKET_KEY`; após restart, login abre direto se a
  sessão seguir válida;
- DM: poll da página de mensagens na mesma sessão emite
  `messages.upsert` no SSE; envio pela caixa de texto da conversa.

## Migração (feature flag)

O serviço roda lado a lado com o TikSocket Python. A ponte só troca
quando `TIKSOCKET_URL` apontar para `http://tiksocket-node:8787`.
Comentários/notificações/posts ainda fazem proxy para o legado se
`TIKSOCKET_LEGACY_URL` estiver definido; sem ele, retornam 501
explícito. Atenção: a sessão salva do Node é incompatível com a do
Python — ao trocar, cada conta escaneia QR uma vez.

## Critério de pronto

1. Gleicylene: QR → código → conectado, sem voltar ao QR.
2. Restart do container: continua conectado, sem novo QR.
3. DM ida e volta na caixa dela pelo Chatwoot.
