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

## Como ligar cada ferramenta

O passo a passo de captao, DevBox, firstmate, t3code e Borg está em [connectors/README.md](../connectors/README.md).

Endpoint MCP público: `https://herdz.diogolean.com/mcp`

Endpoint MCP no tailnet, enquanto o túnel não existir: `https://hermes-swarm.tail4bd83a.ts.net:8443/mcp`

O conector é `connectors/herdz_captain.py`.
