#!/usr/bin/env bash
# HERDZ_EXEC for the captao connector. Reads {"id","title","prompt"} on stdin,
# asks the firstmate captain, and writes only the new reply on stdout.
# Exit 0 when the reply is ready or the wait expires. fm-say.sh exit 3 and 4
# stay non-zero and become a short result. HERDZ_TOKEN is never printed.
set -euo pipefail
unset HERDZ_TOKEN

FM_HOME="${FM_HOME:-${HOME}/firstmate-native-clone}"
HERDR_BIN="${HERDR_BIN:-${FM_HOME}/.local/bin/herdr}"
HERDR_SESSION="${HERDR_SESSION:-firstmate-searchatlas}"
HERDZ_CAPTAIN_AGENT="${HERDZ_CAPTAIN_AGENT:-captain}"
export HERDR_SESSION
export PATH="$(dirname "${HERDR_BIN}"):${PATH:-}"

payload="$(cat)"
prompt="$(printf '%s' "${payload}" | python3 -c 'import json,sys
try:
    data=json.load(sys.stdin)
except Exception:
    sys.exit(2)
if not isinstance(data, dict):
    sys.exit(2)
sys.stdout.write(str(data.get("prompt") or ""))
')" || {
  printf '%s\n' "task json is not readable"
  exit 2
}
if [[ -z "${prompt//[[:space:]]/}" ]]; then
  printf '%s\n' "empty prompt"
  exit 2
fi

say="${FM_HOME}/bin/fm-say.sh"
if [[ ! -x "${say}" ]]; then
  printf '%s\n' "fm-say.sh is missing"
  exit 1
fi
if [[ ! -x "${HERDR_BIN}" ]]; then
  printf '%s\n' "herdr error"
  exit 4
fi

number() {
  python3 -c 'import sys
raw, default = sys.argv[1], float(sys.argv[2])
try:
    value = float(raw)
except ValueError:
    value = default
if value <= 0:
    value = default
print(value)' "$1" "$2"
}
poll="$(number "${HERDZ_CAPTAIN_POLL_SECONDS:-2}" 2)"
quiet="$(number "${HERDZ_CAPTAIN_QUIET_SECONDS:-5}" 5)"
limit="$(number "${HERDZ_CAPTAIN_TIMEOUT_SECONDS:-120}" 120)"

strip_ansi() {
  python3 -c 'import re,sys
text=sys.stdin.read().replace("\r\n","\n").replace("\r","\n")
text=re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)
sys.stdout.write(text)'
}

read_pane() {
  if [[ -n "${HERDZ_CAPTAIN_READ:-}" ]]; then
    bash -c "${HERDZ_CAPTAIN_READ}"
    return
  fi
  "${HERDR_BIN}" agent read "${HERDZ_CAPTAIN_AGENT}"
}

now_ms() {
  date +%s%3N
}

set +e
baseline="$(read_pane | strip_ansi)"
read_code=$?
set -e
if [[ "${read_code}" -ne 0 ]]; then
  printf '%s\n' "herdr error"
  exit 4
fi

set +e
"${say}" "telegram" "${prompt}"
say_code=$?
set -e
if [[ "${say_code}" -ne 0 ]]; then
  case "${say_code}" in
    2) printf '%s\n' "fm-say usage error" ;;
    3) printf '%s\n' "captain pane not found" ;;
    4) printf '%s\n' "herdr error" ;;
    *) printf '%s\n' "fm-say failed" ;;
  esac
  exit "${say_code}"
fi

delta_of() {
  BASELINE="${baseline}" CURRENT="$1" python3 -c 'import os
baseline = os.environ.get("BASELINE", "")
current = os.environ.get("CURRENT", "")
if current.startswith(baseline):
    print(current[len(baseline):].strip(), end="")
    raise SystemExit
b = baseline.splitlines()
c = current.splitlines()
i = 0
while i < len(b) and i < len(c) and b[i] == c[i]:
    i += 1
print("\n".join(c[i:]).strip(), end="")'
}

started="$(now_ms)"
deadline="$(python3 -c 'import sys; print(int(sys.argv[1]) + int(float(sys.argv[2]) * 1000))' "${started}" "${limit}")"
quiet_ms="$(python3 -c 'import sys; print(int(float(sys.argv[1]) * 1000))' "${quiet}")"
last_change="${started}"
latest="${baseline}"
new_text=""

while true; do
  now="$(now_ms)"
  if [[ "${now}" -ge "${deadline}" ]]; then
    if [[ -n "${new_text}" ]]; then
      printf '%s\n\n%s\n' "${new_text}" "captain still working"
    else
      printf '%s\n' "captain still working"
    fi
    exit 0
  fi
  set +e
  current="$(read_pane | strip_ansi)"
  read_code=$?
  set -e
  if [[ "${read_code}" -ne 0 ]]; then
    printf '%s\n' "herdr error"
    exit 4
  fi
  if [[ "${current}" != "${latest}" ]]; then
    latest="${current}"
    last_change="${now}"
    new_text="$(delta_of "${current}")"
  fi
  if [[ -n "${new_text}" && $(( now - last_change )) -ge "${quiet_ms}" ]]; then
    printf '%s\n' "${new_text}"
    exit 0
  fi
  sleep "${poll}"
done
