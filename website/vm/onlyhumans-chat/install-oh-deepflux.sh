#!/bin/bash
# Installs — or, on a rerun, updates — the restored OnlyHumans chat at
# onlyhumans.deepflux.space: the static site + the hub API (the eight original
# OnlyHumans hub handlers on a small loopback HTTP server), the hub's store
# (the byte-identical hub-store program, its own Redis 127.0.0.1:6380, its own
# token and key prefixes) and a Caddy block. Built 2026-12-29 to give the
# DeepFlux Room tab a live community chat again (owner: "lets create a global
# chat room with the word DeepFlux for that room").
#
# Additive: nothing of hub-store, redis-server, deeparzak-* or their files is
# changed. Idempotent: a rerun keeps the token and the Redis password the hub
# already knows, and restarts services only for a reason. Secrets never leave
# this run: no password or token is printed, none stands on a command line.
#
#   upload /opt/oh-deepflux-src to the VM as /tmp/oh-deepflux-src, then as root:
#   bash -s -- <the account that uploaded it> < install-oh-deepflux.sh
set -euo pipefail
umask 022

SRC=/tmp/oh-deepflux-src
NAME=onlyhumans.deepflux.space
API_SERVICE=oh-deepflux-api
STORE_SERVICE=oh-deepflux-store
SITE_ROOT=/opt/sites/onlyhumans
API_ROOT=/opt/oh-deepflux
STORE_ROOT=/opt/oh-deepflux-store
API_LISTEN=127.0.0.1
STORE_LISTEN=127.0.0.1:38120
API_ENV=/etc/oh-deepflux-api.env
STORE_ENV=/etc/oh-deepflux-store.env

UPLOADER=${1:-}
if [ -z "$UPLOADER" ] || ! id -u "$UPLOADER" > /dev/null 2>&1; then
  echo "usage: bash -s -- <the account that uploaded it> < install-oh-deepflux.sh"
  exit 2
fi
test -d "$SRC" || { echo "upload missing: $SRC"; exit 1; }
if [ -L "$SRC" ] || [ "$(stat -c %U "$SRC")" != "$UPLOADER" ]; then
  echo "not used: $SRC is not a directory of $UPLOADER's"
  exit 1
fi
find "$SRC" -type d -exec chmod go-w {} +
find "$SRC" -type f -exec chmod go-w {} +
foreign=$(find "$SRC" \( ! -user "$UPLOADER" -o -type l \) 2>/dev/null | head -5)
if [ -n "$foreign" ]; then echo "not used: files not $UPLOADER's own:"; echo "$foreign"; exit 1; fi

OWN=oh-deepflux
REDIS_OWN=redis-oh2
REDIS_CONF=/etc/redis-oh2/redis-oh2.conf
REDIS_DROPIN_DIR=/etc/systemd/system/redis-server@oh2.service.d
REDIS_DROPIN=$REDIS_DROPIN_DIR/own-user.conf

if id "$REDIS_OWN" > /dev/null 2>&1; then echo "user $REDIS_OWN exists: kept"; else
  useradd --system --user-group --no-create-home --home-dir /var/lib/redis-oh2 --shell /usr/sbin/nologin "$REDIS_OWN"
  echo "user $REDIS_OWN made"
fi
install -d -m 750 -o root -g "$REDIS_OWN" /etc/redis-oh2
install -d -m 700 -o "$REDIS_OWN" -g "$REDIS_OWN" /var/lib/redis-oh2
install -d -m 2750 -o "$REDIS_OWN" -g adm /var/log/redis-oh2
printf 'd /run/redis-oh2 0755 %s %s -\n' "$REDIS_OWN" "$REDIS_OWN" > /etc/tmpfiles.d/redis-oh2.conf
systemd-tmpfiles --create /etc/tmpfiles.d/redis-oh2.conf > /dev/null 2>&1 || true

if [ ! -f "$REDIS_CONF" ]; then
  BASE=/etc/redis/redis.conf.bak-20261227
  [ -f "$BASE" ] || BASE=/etc/redis/redis.conf
  PW=$(openssl rand -hex 24)
  ( umask 027
    tmp=/etc/redis-oh2/.redis-oh2.conf.tmp
    {
      grep -vE '^(requirepass |appendonly |maxmemory |maxmemory-policy )' "$BASE" \
        | sed -e 's/^port 6379$/port 6380/' \
              -e 's#^pidfile /var/run/redis/redis-server.pid$#pidfile /run/redis-oh2/redis-server.pid#' \
              -e 's#^logfile /var/log/redis/redis-server.log$#logfile /var/log/redis-oh2/redis-oh2.log#' \
              -e 's#^dir /var/lib/redis$#dir /var/lib/redis-oh2#'
      printf '\nbind 127.0.0.1 ::1\nrequirepass %s\nappendonly yes\nappendfsync everysec\nmaxmemory 64mb\nmaxmemory-policy noeviction\n' "$PW"
    } > "$tmp" && mv -f "$tmp" "$REDIS_CONF" )
  echo "wrote $REDIS_CONF"
else
  echo "$REDIS_CONF exists: kept"
fi
chown root:"$REDIS_OWN" "$REDIS_CONF"; chmod 640 "$REDIS_CONF"

redis_unit_text() {
cat <<'EOF'
# The restored OnlyHumans chat hub's Redis (redis-server@oh2): its own user
# and its own writable places, so no other Redis on this machine can read it.
[Service]
User=redis-oh2
Group=redis-oh2
ExecStart=
ExecStart=/usr/bin/redis-server /etc/redis-oh2/redis-oh2.conf --supervised systemd --daemonize no
ReadWritePaths=
ReadWritePaths=-/var/lib/redis-oh2
ReadWritePaths=-/var/log/redis-oh2
ReadWritePaths=-/run/redis-oh2
EOF
}
install -d -m 755 "$REDIS_DROPIN_DIR"
redis_unit_text > "$REDIS_DROPIN"; chmod 644 "$REDIS_DROPIN"
systemctl daemon-reload
systemctl enable redis-server@oh2 > /dev/null 2>&1
if [ "$(systemctl is-active redis-server@oh2)" != active ] || ! cmp -s "$REDIS_DROPIN" <(redis_unit_text); then
  systemctl restart redis-server@oh2; sleep 1
fi
echo "redis-server@oh2: $(systemctl is-active redis-server@oh2) as $(ps -o user= -p "$(systemctl show -p MainPID --value redis-server@oh2)" 2>/dev/null)"
OH_PW=$(sed -n 's/^requirepass //p' "$REDIS_CONF")
rc() { REDISCLI_AUTH="$OH_PW" redis-cli -h 127.0.0.1 -p 6380 "$@" </dev/null; }
echo "redis ping: $(rc ping 2>/dev/null)"

if id "$OWN" > /dev/null 2>&1; then echo "user $OWN exists: kept"; else
  useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$OWN"
  echo "user $OWN made"
fi

# --- the hub's store: the hub-store program, byte-identical to the ones
# already on this machine (hub-store and the removed hub-store-oh), with its
# own token, its own Redis and the OnlyHumans key prefixes. ---
install -d -m 755 "$STORE_ROOT"
for f in server.js server.d.ts README.md package.json; do
  install -m 644 "$SRC/store/$f" "$STORE_ROOT/$f"
done
if ! node --check "$STORE_ROOT/server.js"; then echo "store server.js does not parse"; exit 1; fi
if [ ! -f "$STORE_ENV" ]; then
  TOKEN=$(openssl rand -hex 32)
  ( umask 027
    printf 'HUB_STORE_TOKEN=%s\nHUB_STORE_LISTEN=%s\nREDIS_URL=redis://:%s@127.0.0.1:6380\nHUB_STORE_KEY_PREFIXES=peer:,room:,inbox:,rl:,presence\n' \
      "$TOKEN" "$STORE_LISTEN" "$OH_PW" > "$STORE_ENV" )
  echo "wrote $STORE_ENV"
else
  echo "$STORE_ENV exists: kept"
  TOKEN=$(sed -n 's/^HUB_STORE_TOKEN=//p' "$STORE_ENV")
fi
chown root:"$OWN" "$STORE_ENV"; chmod 640 "$STORE_ENV"
cat > "/etc/systemd/system/$STORE_SERVICE.service" <<EOF
[Unit]
Description=Restored OnlyHumans chat hub store (a local Redis behind HTTPS, for the site's hub routes)
After=network.target redis-server@oh2.service
Wants=redis-server@oh2.service

[Service]
Type=simple
User=$OWN
Group=$OWN
EnvironmentFile=$STORE_ENV
ExecStart=/usr/bin/node $STORE_ROOT/server.js
Restart=always
RestartSec=2
RestartPreventExitStatus=2
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=true
LockPersonality=true
CapabilityBoundingSet=
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
MemoryMax=256M

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$STORE_SERVICE" > /dev/null 2>&1
systemctl restart "$STORE_SERVICE"
for i in 1 2 3 4 5 6 7 8 9 10; do
  code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:38120/healthz" 2>/dev/null || true)
  [ "$code" = 200 ] && break
  sleep 1
done
echo "$STORE_SERVICE: $(systemctl is-active $STORE_SERVICE); healthz: http=$code"
if [ "$code" != 200 ]; then journalctl -u "$STORE_SERVICE" --no-pager -n 8 | cut -c1-170; exit 1; fi

# --- the hub API: the original OnlyHumans route handlers behind a small
# loopback server. Its HUB_STORE_URL is the loopback store above (the
# handlers accept http://127.0.0.1 by design — this machine alone). ---
install -d -m 755 "$API_ROOT" "$API_ROOT/handlers" "$API_ROOT/site" "$API_ROOT/site/join-assets"
for f in server.cjs; do install -m 644 "$SRC/api/$f" "$API_ROOT/$f"; done
for f in gk.cjs reg.cjs room.cjs room_id.cjs inbox.cjs inbox_peer.cjs lookup.cjs presence.cjs; do
  install -m 644 "$SRC/api/handlers/$f" "$API_ROOT/handlers/$f"
done
for f in index.html join.html rooms.html 404.html robots.txt favicon-32.png icon-256.png logo.png logo-hero.webp onlyhumans-logo.webp og-image.png og-image-zh.png join-assets/portal-LYXAKEWN.js; do
  install -m 644 "$SRC/site/$f" "$API_ROOT/site/$f"
done
if ! node --check "$API_ROOT/server.cjs"; then echo "server.cjs does not parse"; exit 1; fi
( umask 027
  printf 'PORT=3212\nLISTEN=%s\nOH_GK_B64=lh96HEK5Zw6Fyb2t8bQTy6Z1tl6Pkh0s5ucJVy7nnSw\nOH_GK_VERSION=1.2.0\nHUB_STORE_URL=http://127.0.0.1:38120\nHUB_STORE_TOKEN=%s\n' \
    "$API_LISTEN" "$TOKEN" > "$API_ENV" )
chown root:"$OWN" "$API_ENV"; chmod 640 "$API_ENV"
cat > "/etc/systemd/system/$API_SERVICE.service" <<EOF
[Unit]
Description=Restored OnlyHumans chat hub API (the DeepFlux room), loopback only
After=network.target $STORE_SERVICE.service
Wants=$STORE_SERVICE.service

[Service]
Type=simple
User=$OWN
Group=$OWN
EnvironmentFile=$API_ENV
ExecStart=/usr/bin/node $API_ROOT/server.cjs
Restart=always
RestartSec=2
UMask=0077
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
RestrictNamespaces=true
LockPersonality=true
CapabilityBoundingSet=
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
MemoryMax=256M

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$API_SERVICE" > /dev/null 2>&1
systemctl restart "$API_SERVICE"
for i in 1 2 3 4 5 6 7 8 9 10; do
  code=$(curl -s -m 3 -o /dev/null -w '%{http_code}' "http://127.0.0.1:3212/healthz" 2>/dev/null || true)
  [ "$code" = 200 ] && break
  sleep 1
done
echo "$API_SERVICE: $(systemctl is-active $API_SERVICE); healthz: http=$code"
if [ "$code" != 200 ]; then journalctl -u "$API_SERVICE" --no-pager -n 8 | cut -c1-170; exit 1; fi
echo "gk over the loopback: $(curl -s -m 5 http://127.0.0.1:3212/api/gk)"

# --- the site's static files: Caddy serves them straight from /opt/sites. ---
rm -rf "$SITE_ROOT"; mkdir -p "$SITE_ROOT"
cp -a "$API_ROOT/site/." "$SITE_ROOT/"
chown -R root:root "$SITE_ROOT"; chmod -R u+rwX,go+rX "$SITE_ROOT"
find "$SITE_ROOT" -type d -exec chmod 755 {} +
find "$SITE_ROOT" -type f -exec chmod 644 {} +

# --- Caddy: /api/* of this name to the loopback API, everything else static. ---
site_added=0
caddy_bak=
if ! grep -q "^${NAME} {" /etc/caddy/Caddyfile; then
  caddy_bak="/etc/caddy/Caddyfile.bak-$(date +%Y%m%d-%H%M%S)"
  cp -p /etc/caddy/Caddyfile "$caddy_bak"
  cat >> /etc/caddy/Caddyfile <<EOF

$NAME {
	@api path /api /api/*
	handle @api {
		request_body max_size 128KiB
		reverse_proxy 127.0.0.1:3212 {
			flush_interval -1
		}
	}
	handle {
		root * $SITE_ROOT
		header Cache-Control "public, max-age=0, must-revalidate"
		try_files {path} {path}.html {path}/
		file_server
	}
}
EOF
  echo "site added (previous Caddyfile kept as .bak-*)"
  site_added=1
else
  echo "site present: kept"
fi
if ! caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile > /tmp/caddy-validate-oh.log 2>&1; then
  if [ -n "$caddy_bak" ]; then cp -p "$caddy_bak" /etc/caddy/Caddyfile; fi
  echo "Caddyfile NOT valid — the configuration as it was is put back (see /tmp/caddy-validate-oh.log)"
  exit 1
fi
if [ "$site_added" = 1 ]; then systemctl reload caddy; fi
echo "caddy: $(systemctl is-active caddy); the name resolves here to: $(getent hosts "$NAME" | awk '{print $1}' | head -1)"

for i in 1 2 3 4 5 6 7 8 9 10; do
  code=$(curl -s -m 8 -o /dev/null -w '%{http_code}' "https://$NAME/api/gk" 2>/dev/null || true)
  [ "$code" = 200 ] && break
  sleep 4
done
echo "https://$NAME/api/gk -> $code ($(curl -s -m 8 "https://$NAME/api/gk" 2>/dev/null))"
echo "https://$NAME/join -> $(curl -s -m 8 -o /dev/null -w '%{http_code}' "https://$NAME/join" 2>/dev/null)"
echo "done."
