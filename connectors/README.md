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

No Windows, o clone está em WSL: `/home/diogo/firstmate-native-clone`. Rode o conector **dentro do WSL**. O script `connectors/herdz-captain-exec.sh` é o `HERDZ_EXEC`: lê o JSON no stdin, chama `bin/fm-say.sh "telegram" "<prompt>"` e lê a resposta com `herdr agent read`. Não muda skill nem config do capitão.

Arquivo `~/.config/herdz-captain.env`, modo `600`, fora do git. O valor do token fica só nesse arquivo. Não use o token na linha de comando, no unit, nem no log.

```bash
HERDZ_URL=https://herdz.diogolean.com
HERDZ_TOKEN=example
HERDZ_NAME=captao
HERDZ_MACHINE=wsl
HERDZ_CAPABILITIES=omp,alert
HERDZ_EXEC=/home/diogo/hermes-swarm/connectors/herdz-captain-exec.sh
FM_HOME=/home/diogo/firstmate-native-clone
HERDR_BIN=/home/diogo/firstmate-native-clone/.local/bin/herdr
HERDR_SESSION=firstmate-searchatlas
HERDZ_CAPTAIN_AGENT=captain
```

`FM_HOME` default é `~/firstmate-native-clone`. `HERDR_BIN` default é `$FM_HOME/.local/bin/herdr`. O script exporta `HERDR_SESSION` (default `firstmate-searchatlas`) antes de chamar o herdr e o `fm-say.sh`. A aba lida é `herdr agent read "$HERDZ_CAPTAIN_AGENT"` (default `captain`).

`fm-say.sh` escreve `[from telegram] <texto>`, aperta Enter e registra em `logs/conversations.log`. Saída 3 vira `captain pane not found`; saída 4 vira `herdr error`. As duas continuam com saída diferente de zero. Uma resposta estável por cerca de 5s volta só o texto novo. Depois de 120s o script devolve o que já apareceu e a linha `captain still working`, com saída 0. `HERDZ_CAPTAIN_POLL_SECONDS`, `HERDZ_CAPTAIN_QUIET_SECONDS` e `HERDZ_CAPTAIN_TIMEOUT_SECONDS` mudam esses tempos.

`bin/fm-needs-diogo-alert.sh` continua sendo o alerta local. O conector não substitui esse script. Se quiser dispará-lo quando uma tarefa chegar, use `HERDZ_ALERT_CMD` com o caminho do script. Ele não recebe o token.

Unit de usuário (`~/.config/systemd/user/herdz-captain.service`), também em `connectors/herdz-captain.user.service`:

```ini
[Service]
EnvironmentFile=%h/.config/herdz-captain.env
ExecStart=/usr/bin/python3 %h/hermes-swarm/connectors/herdz_captain.py
Restart=on-failure
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now herdz-captain.service
```

O log do conector só tem o id da tarefa e o status. Não grave o token nele.

Enquanto o túnel público não existir, `HERDZ_URL` é `https://hermes-swarm.tail4bd83a.ts.net:8443`.

No Telegram do HERDZ, `/captao <texto>` em qualquer chat ou tópico permitido vai para esse capitão. O plugin `swarm-bot` engole o comando para o gateway não responder. Um bot só do capitão, em que toda mensagem segue sem comando, só liga se existir outro token em `/srv/hermes/secrets/captain-bot.env` (`CAPTAIN_BOT_TOKEN`). Esse token não pode ser o do bot do HERDZ, e não entra no `config.yaml` nem no env do gateway. Os perfis `captain-first-mate` e `search-atlas-priority` não são esse bot.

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
