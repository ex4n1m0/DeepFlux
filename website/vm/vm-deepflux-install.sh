#!/bin/bash
# First install (or re-run) of DeepFlux's API runner on the owner's VM, in one
# go: the steps of website/vm/README.md, "First install", 1 to 5, done
# non-interactively. Run as root.
#   vm-deepflux-install.sh     (the tarball is /tmp/deepflux-vm.tgz, holding
#                               api/ and vm/ from the repository's website/;
#                               it is removed after)
# Makes the two secrets on the VM itself and prints neither, nor any value of
# /etc/deepflux-api/env or of the Redis config. A re-run keeps them.
#
# NOT step 6: the site's block in Caddy. That goes in together with the
# domain's DNS record (no certificate is issued while the name still points
# elsewhere), and that is the owner's decision - see the README's open items.
set -euo pipefail
TGZ=/tmp/deepflux-vm.tgz
BASE=/opt/deepflux-api
ENV_FILE=/etc/deepflux-api/env
REDIS_CONF=/etc/redis-deepflux/redis-deepflux.conf
mask() { sed -E 's/[A-Za-z0-9+\/=_.-]{28,}/<masked>/g'; }
die() { echo "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -f "$TGZ" ] || die "no tarball: $TGZ"
[ "$(command -v node)" = /usr/bin/node ] || die "node is not /usr/bin/node but: $(command -v node || echo none)"
[ -x /usr/bin/redis-server ] || die "no /usr/bin/redis-server"
[ -f /lib/systemd/system/redis-server@.service ] || die "no redis-server@.service template unit"
[ "$(command -v python3)" = /usr/bin/python3 ] || die "python3 is not where this script expects it"

W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
tar xzf "$TGZ" --no-same-owner -C "$W"
[ -f "$W/vm/runner.js" ] && [ -d "$W/api" ] && [ -f "$W/vm/redis-deepflux.conf" ] || die "the tarball holds no vm/runner.js, vm/redis-deepflux.conf and api/"
[ "$(ls "$W/api" | wc -l)" = 4 ] || die "expected four files in api/, found $(ls "$W/api" | wc -l)"
for f in download heartbeat room stats; do [ -f "$W/api/$f.js" ] || die "api/$f.js is missing"; done
[ "$(grep -c '^requirepass REPLACE_WITH_A_PASSWORD$' "$W/vm/redis-deepflux.conf")" = 1 ] || die "the repository's redis-deepflux.conf does not hold exactly one password placeholder"
echo "node $(node --version), $(redis-server --version | sed -E 's/.*v=([0-9.]+).*/redis-server \1/'), systemd $(systemctl --version | head -1 | cut -d' ' -f2)"

# 1. Two service users, no shell, no home.
getent group redis-deepflux >/dev/null || groupadd --system redis-deepflux
id redis-deepflux >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin -g redis-deepflux redis-deepflux
id deepflux-api >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin deepflux-api
echo "users: $(id redis-deepflux), $(id deepflux-api)"

# 2. The code, replaced whole. The copies of the four functions are byte-identical.
install -d -o root -g root -m 0755 "$BASE"
rm -rf "$BASE.new" "$BASE.old"
install -d -o root -g root -m 0755 "$BASE.new/api" "$BASE.new/vm"
install -o root -g root -m 0644 "$W"/api/*.js "$BASE.new/api/"
install -o root -g root -m 0644 "$W"/vm/* "$BASE.new/vm/"
if [ -e "$BASE" ]; then mv "$BASE" "$BASE.old"; fi
mv "$BASE.new" "$BASE"
rm -rf "$BASE.old"
rm -f "$TGZ"
if cmp -s <(cd "$W/api" && sha256sum download.js heartbeat.js room.js stats.js) <(cd "$BASE/api" && sha256sum download.js heartbeat.js room.js stats.js)
then echo "api/: the four function files are byte-identical to the tarball's"; else die "the installed function files differ from the tarball's"; fi

# 3 and 4a. The two secrets, made here the first time, written where only the
# right reader gets them, never printed. A re-run keeps what is there.
if [ ! -e "$ENV_FILE" ] && [ ! -e "$REDIS_CONF" ]; then
  TOKEN=$(openssl rand -hex 32)
  RPASS=$(openssl rand -hex 32)
  umask 077
  install -d -o root -g root -m 0700 /etc/deepflux-api
  printf '%s\n' \
    'UPSTASH_REDIS_REST_URL=https://deepflux-vm.upstash.io' \
    "UPSTASH_REDIS_REST_TOKEN=$TOKEN" \
    "DEEPFLUX_REDIS_URL=redis://:$RPASS@127.0.0.1:6381/0" \
    'PORT=8787' > "$ENV_FILE"
  chown root:root "$ENV_FILE"; chmod 0600 "$ENV_FILE"
  install -d -o root -g redis-deepflux -m 0750 /etc/redis-deepflux
  DEEPFLUX_REDIS_PASS="$RPASS" python3 - "$W/vm/redis-deepflux.conf" "$REDIS_CONF.new" <<'PY'
import os, sys
source, target = sys.argv[1], sys.argv[2]
text = open(source, encoding="utf-8").read()
marker = "requirepass REPLACE_WITH_A_PASSWORD"
if text.count(marker) != 1:
    raise SystemExit("the config does not hold exactly one placeholder")
with open(target, "w", encoding="utf-8") as handle:
    handle.write(text.replace(marker, "requirepass " + os.environ["DEEPFLUX_REDIS_PASS"]))
PY
  chown root:redis-deepflux "$REDIS_CONF.new"; chmod 0640 "$REDIS_CONF.new"
  mv "$REDIS_CONF.new" "$REDIS_CONF"
  unset TOKEN RPASS
  echo "secrets: made on the VM (the runner's token, Redis's password); written to $ENV_FILE (root 0600) and $REDIS_CONF (root:redis-deepflux 0640)"
elif [ -e "$ENV_FILE" ] && [ -e "$REDIS_CONF" ]; then
  echo "secrets: kept (both files are there already)"
else
  die "one of $ENV_FILE and $REDIS_CONF exists and the other does not: settle that by hand"
fi
umask 022
[ "$(grep -c '^requirepass REPLACE_WITH' "$REDIS_CONF")" = 0 ] || die "the Redis config still holds the password placeholder"

# 4b. The Redis instance, through the stock template unit, as its own user.
install -d -o redis-deepflux -g redis-deepflux -m 0700 /var/lib/redis-deepflux
D=/etc/systemd/system/redis-server@deepflux.service.d
install -d -o root -g root -m 0755 "$D"
cat > "$D/deepflux.conf" <<'EOF'
[Service]
User=redis-deepflux
Group=redis-deepflux
ExecStart=
ExecStart=/usr/bin/redis-server /etc/redis-deepflux/redis-deepflux.conf --supervised systemd --daemonize no
ReadWritePaths=
ReadWritePaths=/etc/redis-deepflux
ReadWritePaths=/var/lib/redis-deepflux
ReadWritePaths=-/run/redis-deepflux
EOF
chown root:root "$D/deepflux.conf"; chmod 0644 "$D/deepflux.conf"
install -o root -g root -m 0644 "$W/vm/redis-deepflux-memory.conf" "$D/memory.conf"
systemctl daemon-reload
systemctl enable redis-server@deepflux >/dev/null 2>&1
systemctl restart redis-server@deepflux
redis_pw() { ( set -a; . "$ENV_FILE"; set +a; p="${DEEPFLUX_REDIS_URL#redis://:}"; printf '%s' "${p%%@*}" ); }
for _ in $(seq 1 30); do
  REDISCLI_AUTH="$(redis_pw)" redis-cli -p 6381 PING >/dev/null 2>&1 && break
  sleep 0.5
done
echo "redis on 127.0.0.1:6381: $(REDISCLI_AUTH="$(redis_pw)" redis-cli -p 6381 PING 2>&1 | head -1)"
echo "redis without the password: $(redis-cli -p 6381 PING 2>&1 | head -1 | cut -c1-60)"
echo "redis keys: $(REDISCLI_AUTH="$(redis_pw)" redis-cli -p 6381 DBSIZE 2>&1 | head -1), append-only: $(REDISCLI_AUTH="$(redis_pw)" redis-cli -p 6381 INFO persistence 2>&1 | tr -d '\r' | awk -F: '/^aof_enabled:/{print $2}')"

# 5. The runner.
systemd-analyze verify /etc/systemd/system/redis-server@deepflux.service 2>&1 | mask | head -5 || true
install -o root -g root -m 0644 "$W/vm/deepflux-api.service" /etc/systemd/system/deepflux-api.service
systemctl daemon-reload
systemd-analyze verify /etc/systemd/system/deepflux-api.service 2>&1 | mask | head -5 || true
systemctl enable deepflux-api >/dev/null 2>&1
systemctl restart deepflux-api
code=000
for _ in $(seq 1 40); do
  code="$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8787/api/stats || true)"
  [ "$code" = "200" ] && break
  sleep 0.5
done
echo "runner on 127.0.0.1:8787: /api/stats HTTP $code"
echo "service: redis-server@deepflux $(systemctl is-active redis-server@deepflux), deepflux-api $(systemctl is-active deepflux-api)"
echo "memory ceilings: redis $(systemctl show redis-server@deepflux -p MemoryMax -p MemoryHigh --value | tr '\n' ' ')| runner $(systemctl show deepflux-api -p MemoryMax -p MemoryHigh --value | tr '\n' ' ')"
echo "journal (runner):"; journalctl -u deepflux-api -n 8 --no-pager -o cat 2>&1 | mask
echo "journal (redis):"; journalctl -u redis-server@deepflux -n 5 --no-pager -o cat 2>&1 | mask

# The suite on this machine's Node, with the installed files.
echo "tests: $(cd "$BASE/vm" && node --test runner.test.js 2>&1 | grep -E '^(# |ℹ )(tests|pass|fail|skipped) ' | tr '\n' ' ')"

echo "-----"
echo "installed. The site's block in Caddy is NOT in: it goes in with the domain's DNS record."
echo "disk free: $(df -h / | awk 'NR==2 {print $4}')  memory available: $(free -m | awk 'NR==2 {print $7}') MB"
