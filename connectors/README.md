# Conector de capitão HERDZ

Um capitão fica na máquina dele (WSL, DevBox, firstmate) e abre uma conexão **de saída** para o HERDZ. O HERDZ não liga para essa máquina. NAT e WSL não precisam de porta aberta.

O token é criado em Settings → HERDZ MCP hub, escopo **Full**, e fica só em `HERDZ_TOKEN`. Não coloque o token na linha de comando, no git, nem em log.

```bash
export HERDZ_URL="https://herdz.diogolean.com"
export HERDZ_TOKEN="example"
export HERDZ_NAME="captao"
export HERDZ_MACHINE="wsl"
export HERDZ_CAPABILITIES="omp,alert"
export HERDZ_EXEC='seu-comando-que-le-json-no-stdin'
python3 connectors/herdz_captain.py
```

Enquanto o túnel público não existir, use o Tailscale:

```bash
export HERDZ_URL="https://hermes-swarm.tail4bd83a.ts.net:8443"
```

`HERDZ_EXEC` recebe no stdin um JSON `{"id","title","prompt"}` e escreve o resultado no stdout. Código 0 vira `done`; qualquer outro vira `error`. O processo filho não recebe `HERDZ_TOKEN`.

`HERDZ_TRANSPORT=auto` tenta websocket e, se o upgrade falhar, usa long-poll em `/captains/poll`. `HERDZ_ONCE=1` faz uma rodada e sai (útil para teste).

O painel mostra o capitão em Captains. Uma tarefa despachada no painel, ou pela tool MCP `dispatch_captain_task`, aparece aqui.

## captao (WSL, omp)

No Windows, o clone está em WSL: `/home/diogo/firstmate-native-clone`. Rode o conector **dentro do WSL**.

1. Leia `docs/how-bots-use-the-captain.md` nesse clone e aponte `HERDZ_EXEC` para o comando que o documento usa para entregar um pedido ao captao. O conector não inventa a API do omp.
2. `bin/fm-needs-diogo-alert.sh` continua sendo o alerta local de quando o capitão precisa de você. O conector não substitui esse script. Se quiser dispará-lo quando uma tarefa chegar, use `HERDZ_ALERT_CMD` com o caminho do script. Ele não recebe o token.
3. Nome sugerido: `HERDZ_NAME=captao`, `HERDZ_MACHINE=wsl`, `HERDZ_CAPABILITIES=omp,alert`.

Exemplo de sessão que sobrevive ao fechar o terminal, sem systemd:

```bash
nohup python3 "$HOME/herdz_captain.py" >> "$HOME/herdz-captain.log" 2>&1 &
```

O conector só grava o id da tarefa e o status. Não grave o token nesse log.

## DevBox

O mesmo arquivo. `HERDZ_NAME=devbox`, `HERDZ_MACHINE` com o nome da máquina, `HERDZ_EXEC` com o comando dessa imagem. Uma unit de usuário basta:

```ini
[Service]
EnvironmentFile=%h/.config/herdz-captain.env
ExecStart=/usr/bin/python3 /opt/herdz_captain.py
Restart=on-failure
```

O `EnvironmentFile` fica fora do git, modo `600`, com `HERDZ_TOKEN=...`.

## firstmate

O mesmo conector, com `HERDZ_NAME=firstmate` e o `HERDZ_EXEC` do harness firstmate. Não há outro binário.

## t3code

O t3code já fala MCP. Não use o conector. Aponte o cliente MCP dele para o HERDZ:

```json
{
  "mcpServers": {
    "herdz": {
      "url": "https://herdz.diogolean.com/mcp",
      "headers": {
        "Authorization": "Bearer example"
      }
    }
  }
}
```

Escopo **Full** se ele for mandar mensagem ou despachar tarefa. Escopo **Read-only** se ele só for ler. O caminho `/mcp` precisa da regra de bypass do Cloudflare Access descrita em `docs/herdz-online.md`. O token continua obrigatório. Enquanto o domínio público não resolver, a URL é `https://hermes-swarm.tail4bd83a.ts.net:8443/mcp`.

## Borg (Search Atlas)

Só documentação. Não há código no repositório deles.

Crie em Settings um token chamado `borg` com escopo **Read-only** e entregue esse valor no canal que o Borg já usa para segredos. Esse token pode listar agentes, ler conversa, listar capitães e ler status/log de run. Não pode enviar mensagem nem despachar tarefa. Não commite o token e não abra pull request no repositório do Search Atlas.
