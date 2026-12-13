# HERDZ online

O painel continua em `127.0.0.1:9120`. O Tailscale Serve em `https://hermes-swarm.tail4bd83a.ts.net:8443` não muda. O túnel Cloudflare publica o mesmo processo em `https://herdz.diogolean.com` sem abrir porta na Oracle. A security list segue TCP 22 e ICMP.

Nada disso vai para a VM `10.0.0.30` (Omni-Engine).

## O que o painel aceita atrás do proxy

- Origens do navegador: `https://herdz.diogolean.com` e `https://hermes-swarm.tail4bd83a.ts.net:8443`. Outra origem não recebe CORS.
- Cookie de sessão `hsb`: `HttpOnly`, `SameSite=Lax`, `Path=/`, e `Secure` quando o proxy diz que a página é HTTPS (`X-Forwarded-Proto` ou `CF-Visitor`).
- `Host` fora da lista não vira URL absoluta. O Google Desktop continua em `http://127.0.0.1:53682/...`.
- CSS e JS da página levam `?v=` com o hash dos arquivos. O service worker sobe de cache quando a casca muda.
- `/mcp` em GET segura um stream `text/event-stream` com `X-Accel-Buffering: no` e `Cache-Control: no-cache`. POST devolve JSON, ou SSE se o cliente só aceitar `text/event-stream`.

## Túnel

O segredo `CLOUDFLARE_TUNNEL_TOKEN` não está no git. Quando ele existir:

Exporte `CLOUDFLARE_TUNNEL_TOKEN` no ambiente (não na linha de comando) e rode:

```bash
sudo --preserve-env=CLOUDFLARE_TUNNEL_TOKEN bash deploy/oracle/install-cloudflared.sh
```

O script grava o token em `/srv/hermes/secrets/cloudflared.env` (modo `600`) e sobe `cloudflared-herdz.service`. O token não entra no argv, no unit, nem no stdout.

No Zero Trust, no túnel desse token, o hostname público é:

| Campo | Valor |
| --- | --- |
| Subdomain | `herdz` |
| Domain | `diogolean.com` |
| Type | HTTP |
| URL | `127.0.0.1:9120` |

Um túnel por token **ignora** `deploy/oracle/cloudflared-ingress.example.yml`. Esse arquivo só documenta a mesma rota. Configure o Access **antes** de o DNS público apontar para o túnel.

## Cloudflare Access

O login do Google fica na frente do painel. `/mcp` e `/captains` não passam pelo login do navegador, porque t3code, Borg e o conector não seguem redirect de cookie. Eles ainda precisam do bearer `herdz_...`. Sem o bearer o HERDZ responde 401.

Crie três aplicações self-hosted (o plano Zero Trust gratuito chega). A aplicação mais específica ganha do domínio inteiro.

1. **HERDZ panel**
   - Domínio: `herdz.diogolean.com`
   - Política: **Allow**
   - Include: Login method Google, e-mail do Diogo
   - Não use Bypass nesta aplicação

2. **HERDZ mcp**
   - Domínio: `herdz.diogolean.com/mcp`
   - Política: **Bypass**
   - Include: Everyone
   - O HERDZ exige `Authorization: Bearer`

3. **HERDZ captains**
   - Domínio: `herdz.diogolean.com/captains`
   - Política: **Bypass**
   - Include: Everyone
   - Vale para `/captains/register`, `/captains/poll`, `/captains/ws` e `/captains/tasks/...`
   - O HERDZ exige bearer de escopo **Full**

Alternativa mais estreita, se o cliente souber mandar os dois headers da Cloudflare além do bearer: na aplicação 2 ou 3, Action **Service Auth**, Include o service token (por exemplo `herdz-machines`). O conector e o t3code, do jeito que estão, só mandam o bearer. Para esses, a ação certa é **Bypass**, não Service Auth.

Não crie bypass para `/` nem para `/api/`. Settings e Captains no navegador continuam atrás do Google e do login `diogo` do painel.

## Tokens

Settings → HERDZ MCP hub. O valor aparece uma vez. O disco guarda só o SHA-256, em `/srv/hermes/swarm-bot/mcp-tokens.json`, modo `600`.

| Escopo | Pode | Não pode |
| --- | --- | --- |
| Read-only | `list_agents`, `read_conversation`, `list_captains`, `get_run_status`, `get_run_logs` | enviar mensagem, registrar capitão, despachar tarefa, abrir `/captains` |
| Full | o de cima, mais `send_agent_message`, `register_captain`, `dispatch_captain_task`, e o conector | — |

Borg (Search Atlas) recebe só um token Read-only. Não há código no repositório deles.

## Gmail

O cartão Gmail em Conexões usa o mesmo cliente Web do login do painel. Não há senha do Gmail no disco. O browser vai ao consentimento do Google e volta para o painel em `/?conexoes=gmail`, com o estado `Connected` e o e-mail da conta. O estado OAuth começa com `hg_` (o login continua `hl_`).

Os tokens ficam só em `/srv/hermes/secrets/connection-tokens.bin`, cifrados com a chave `/srv/hermes/secrets/connection-tokens.key`, na entrada `account:gmail`. O painel apaga `/srv/hermes/google_token.json` se esse arquivo ainda existir, e não volta a escrevê-lo.

O gateway não lê esse arquivo. Ele sobe `python3 /opt/data/bin/herdz-gmail-mcp`, que só encaminha o stdio para o socket `/srv/hermes/swarm-bot/gmail-mcp.sock` (no contentor, `/opt/data/swarm-bot/gmail-mcp.sock`). O processo do painel é quem refresca o access token e chama a API do Gmail. Enviar e apagar passam pelo mesmo approval das outras conexões: o cartão e Settings → Approvals mostram Approve / Deny.

Por omissão só o perfil `general` recebe o servidor. `captain-first-mate` nunca recebe. Marcar outro agente grava o bloco em `mcp_servers` desse perfil.

Reinícios:

- `hermes-swarm-bot` uma vez, para carregar este código (o socket e o cartão).
- O contentor `hermes-swarm-gateway-1` depois de ligar o Gmail, e outra vez se um perfil novo for marcado. O Hermes só passa a ver a ferramenta quando o processo do gateway arranca com o `mcp_servers` já escrito.
- Refresh do token, Disconnect e Reconnect não precisam de reiniciar o gateway se esse perfil já tinha o processo. Se as ferramentas calarem depois de um restart do painel, reinicie o gateway outra vez.

Não há variável nova se `HERDZ_GOOGLE_CLIENT_ID` e `HERDZ_GOOGLE_CLIENT_SECRET` já estão no ambiente do painel. No cliente Web do Google Cloud os redirects já registados chegam: `https://herdz.diogolean.com/oauth/google/callback` e `https://hermes-swarm.tail4bd83a.ts.net:8443/oauth/google/callback`. Falta ativar a Gmail API e acrescentar no ecrã de consentimento `gmail.readonly`, `gmail.compose` e `gmail.modify`. O aviso de aplicação não verificada é esperado.

O botão Send to Telegram manda uma mensagem privada só quando `TELEGRAM_ALLOWED_USER_IDS` tem um único id numérico. O link é `https://herdz.diogolean.com/oauth/google/gmail/start` e continua a exigir a sessão do painel.

## Como ligar cada ferramenta

O passo a passo de captao, DevBox, firstmate, t3code e Borg está em [connectors/README.md](../connectors/README.md).

Endpoint MCP público: `https://herdz.diogolean.com/mcp`

Endpoint MCP no tailnet, enquanto o túnel não existir: `https://hermes-swarm.tail4bd83a.ts.net:8443/mcp`

O conector é `connectors/herdz_captain.py`.
