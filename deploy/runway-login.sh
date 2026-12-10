#!/usr/bin/env bash
# Renew the video worker's Runway login (episode speech, docs/daily-video.md). Run it from the Mac with the callback
# tunnel, then open the printed address within 5 minutes and approve with the company Runway account:
#   ssh -t -i ~/.ssh/quant-company-lightsail-rsa -L 8766:127.0.0.1:8766 ubuntu@15.165.137.122 \
#     sudo bash /opt/quant-company/current/deploy/runway-login.sh [login|status]
# The login lasts 30 days. The old login is set aside first, so every login registers a new client: on 2026-11-10 the
# kept client was refused ("invalid client_id: State expired"). A failed login puts the old one back. Afterwards the
# episodes that stopped at the speech step (runway_unavailable) start again. Only the login state and its lapse are
# printed, never a token.
set -euo pipefail

auth=/var/lib/quant-company/media-auth
worker=quant-company-video-worker-1
names=(runway-client.json runway-tokens.json)

status() {
  python3 - "$auth/runway-tokens.json" <<'PY'
import json, os, sys
from datetime import datetime, timedelta, timezone
path = sys.argv[1]
try:
    life = json.load(open(path)).get("expires_in")
except FileNotFoundError:
    print("Runway: not logged in")
    sys.exit(0)
when = (datetime.fromtimestamp(int(os.stat(path).st_mtime) + life, timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M KST")
        if isinstance(life, int) and life > 0 else "unknown")
print("Runway: logged in, lapses", when)
PY
}

resume() {
  docker exec -i quant-company-postgres-1 psql -U postgres -d quant_company -At -c \
    "SELECT id FROM video_jobs WHERE state='blocked' AND error='runway_unavailable' AND updated_at>now()-interval '24 hours'" |
    while read -r job; do
      [ -n "$job" ] || continue
      echo "restart episode $job"
      docker exec "$worker" python /app/entrypoint.py quant-company video retry --job-id "$job" \
        --note "Runway 로그인을 다시 한 뒤 음성 단계부터 다시 시작(deploy/runway-login.sh)" || true
    done
}

case "${1:-login}" in
  login)
    aside=".old-$(date +%Y%m%d-%H%M%S)"
    for name in "${names[@]}"; do
      if [ -e "$auth/$name" ]; then mv "$auth/$name" "$auth/$name$aside"; fi
    done
    if ! docker exec -it "$worker" quant-company video-auth runway --listen-host 0.0.0.0; then
      for name in "${names[@]}"; do
        if [ -e "$auth/$name$aside" ]; then mv -f "$auth/$name$aside" "$auth/$name"; fi
      done
      echo 'Runway login failed; the previous login is back in place.' >&2
      exit 1
    fi
    status
    resume ;;
  status) status ;;
  *) echo 'Usage: sudo bash deploy/runway-login.sh [login|status]' >&2; exit 2 ;;
esac
