# Civitai Expert

Ultra-realistic Civitai photos. The default model is deepseek-flash.

| | |
| --- | --- |
| Distribution name | `civitai-expert` |
| Display name | Civitai Expert |
| Router bias | `economy` |
| Hermes requirement | `>=0.23.0` |

## Tools

`civitai_generate` (toolset `civitai`) and the file toolset. Other toolsets are disabled.

## Configure

Set `CIVITAI_API_KEY` in the Hermes home environment or `secrets/hermes.env`. Leave it empty in git. Profile install copies it into this profile's `.env` when the line is missing. The token is never logged.

Optional: `CIVITAI_LORA_TRIGGER` overrides the default trigger word `Nerd Greta`. The tool model is `base` or `turbo`.

## Install

```
HERMES_HOME=/path/to/hermes-home hermes profile install /path/to/profiles/civitai-expert --name civitai-expert -y
```
