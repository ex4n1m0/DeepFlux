#!/bin/bash
# The DeepFlux API runner's contract, read on the VM itself against
# 127.0.0.1:8787 (nothing here goes through Caddy). Run as root.
# Leaves the Redis it shares with the runner as it found it: the one counted
# download and the one heartbeat this makes are taken out again.
set -uo pipefail
B=http://127.0.0.1:8787
fail=0
ok() { echo "OK    $*"; }
bad() { echo "FAIL  $*"; fail=1; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }
body() { curl -s "$@"; }
redis() { ( set -a; . /etc/deepflux-api/env; set +a; p="${DEEPFLUX_REDIS_URL#redis://:}"; REDISCLI_AUTH="${p%%@*}" redis-cli -p 6381 "$@" 2>&1 | tr -d '\r' ); }
json() { curl -s -X POST -H 'content-type: application/json' -d "$2" "$B$1"; }

ID="vm-check-$$"
echo "== before: keys $(redis DBSIZE), runner rss $(ps -o rss= -C node | awk 'NR==1') KB (all node processes: $(ps -o rss= -C node | tr '\n' '+')KB)"

# 1. The four functions, as the app and the page call them.
s=$(body "$B/api/stats"); case "$s" in '{"online":'*',"downloads":'*) ok "GET /api/stats -> $s";; *) bad "GET /api/stats -> $s";; esac
h=$(json /api/heartbeat "{\"id\":\"$ID\",\"v\":\"0\",\"os\":\"check\"}"); case "$h" in '{"ok":true,'*) ok "heartbeat -> $h";; *) bad "heartbeat -> $h";; esac
l=$(json /api/heartbeat "{\"id\":\"$ID\",\"leave\":true}"); case "$l" in '{"ok":true,'*) ok "heartbeat leave -> $l";; *) bad "heartbeat leave -> $l";; esac
c=$(code -X OPTIONS "$B/api/heartbeat"); [ "$c" = "204" ] && ok "OPTIONS heartbeat -> $c" || bad "OPTIONS heartbeat -> $c"
c=$(code "$B/api/heartbeat"); [ "$c" = "405" ] && ok "GET heartbeat -> $c" || bad "GET heartbeat -> $c"
h=$(json /api/heartbeat '{}'); case "$h" in '{"ok":false,"error":"missing id"}') ok "heartbeat without an id -> $h";; *) bad "heartbeat without an id -> $h";; esac
m=$(body "$B/api/room?mode=myip"); case "$m" in '{"ok":true,"ip":"127.0.0.1"}') ok "room myip -> $m";; *) bad "room myip -> $m";; esac
r=$(body "$B/api/room?room=$ID"); [ "$r" = '{"ok":true,"blob":null}' ] && ok "room GET (none) -> $r" || bad "room GET (none) -> $r"
R="vm-check-room-$$"
a=$(json /api/room "{\"action\":\"announce\",\"room\":\"$R\",\"token\":\"host-one\",\"blob\":\"blob-one\"}"); [ "$a" = '{"ok":true}' ] && ok "room announce -> $a" || bad "room announce -> $a"
t=$(json /api/room "{\"action\":\"announce\",\"room\":\"$R\",\"token\":\"host-two\",\"blob\":\"blob-two\"}"); [ "$t" = '{"ok":true,"taken":true,"blob":"blob-one"}' ] && ok "room announce by another -> $t" || bad "room announce by another -> $t"
f=$(json /api/room "{\"action\":\"refresh\",\"room\":\"$R\",\"token\":\"host-two\",\"blob\":\"blob-two\"}"); [ "$f" = '{"ok":false,"taken":true}' ] && ok "room refresh by the other -> $f" || bad "room refresh by the other -> $f"
g=$(body "$B/api/room?room=$R"); [ "$g" = '{"ok":true,"blob":"blob-one"}' ] && ok "room GET -> $g" || bad "room GET -> $g"
v=$(json /api/room "{\"action\":\"leave\",\"room\":\"$R\",\"token\":\"host-one\"}"); [ "$v" = '{"ok":true}' ] && ok "room leave -> $v" || bad "room leave -> $v"
g=$(body "$B/api/room?room=$R"); [ "$g" = '{"ok":true,"blob":null}' ] && ok "room GET after leave -> $g" || bad "room GET after leave -> $g"
ttl=$(redis TTL "df:room:$R"); echo "      (the record's ttl after leave: $ttl; -2 means gone)"

# 2. The counted download: a 302, and the counters move. Taken out again below.
curl -s -D /tmp/df-h.$$ -o /dev/null "$B/api/download?f=DeepFlux10.0Setup.exe"
loc=$(grep -i '^location:' /tmp/df-h.$$ | tr -d '\r' | cut -d' ' -f2-); cc=$(grep -i '^cache-control:' /tmp/df-h.$$ | tr -d '\r' | cut -d' ' -f2-)
[ "$loc" = "/deepflux/DeepFlux10.0Setup.exe" ] && ok "download -> 302 to $loc ($cc)" || bad "download -> $loc"
s=$(body "$B/api/stats"); case "$s" in *'"downloads":1}') ok "stats after one counted download -> $s";; *) bad "stats after one counted download -> $s";; esac
d=$(code "$B/api/download?f=bogus.exe"); [ "$d" = "400" ] && ok "download, a name outside the pattern -> $d" || bad "download bogus -> $d"
echo "      counters in Redis: total=$(redis GET df:dl:total) file=$(redis GET df:dl:DeepFlux10.0Setup.exe)"

# 3. What is not served.
for p in /api /api/ /api/nope /api/room.js /api/../room.js /apix/room /; do
  c=$(code --path-as-is "$B$p"); [ "$c" = "404" ] && ok "$p -> $c" || bad "$p -> $c"
done
src=$(body "$B/api/room.js"); case "$src" in *module.exports*) bad "the function's source is served";; *) ok "no function source under /api";; esac

# 4. Bodies: too large is refused without being read; a slow one is cut off.
big=$(head -c 70000 /dev/zero | tr '\0' 'a')
c=$(curl -s -o /dev/null -D /tmp/df-h2.$$ -w '%{http_code}' -X POST -H 'content-type: application/json' --data-binary "{\"id\":\"$big\"}" "$B/api/heartbeat")
cn=$(grep -i '^connection:' /tmp/df-h2.$$ | tr -d '\r' | cut -d' ' -f2-)
[ "$c" = "413" ] && ok "a 70 KB body -> $c (connection: $cn)" || bad "a 70 KB body -> $c"
h=$(json /api/heartbeat "{\"id\":\"$ID-after\",\"v\":\"1\"}"); case "$h" in '{"ok":true,'*) ok "the next request after it is normal -> $h";; *) bad "the next request after a 413 -> $h";; esac
json /api/heartbeat "{\"id\":\"$ID-after\",\"leave\":true}" >/dev/null
slow=$(python3 - <<'PY'
import socket, time
s = socket.create_connection(("127.0.0.1", 8787), timeout=5)
s.sendall(b"POST /api/heartbeat HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"id\":\"slow")
t0 = time.time()
s.settimeout(25)
try:
    data = s.recv(4096)
except socket.timeout:
    data = b"(nothing in 25 s)"
print("%.1fs %s | %s" % (time.time() - t0, data.split(b"\r\n")[0].decode("latin1"), next((l.decode("latin1") for l in data.split(b"\r\n") if l.lower().startswith(b"connection:")), "no connection header").lower()))
s.close()
PY
)
case "$slow" in
  1[0-9].*"HTTP/1.1 500"*"connection: close") ok "a body that never finishes -> $slow";;
  *) bad "a body that never finishes -> $slow";;
esac
h=$(json /api/heartbeat "{\"id\":\"$ID-after2\",\"v\":\"1\"}"); case "$h" in '{"ok":true,'*) ok "the next request after the cut-off is normal -> $h";; *) bad "the next request after the cut-off -> $h";; esac
parked=$(python3 - <<'PROBE'
import socket, time
s = socket.create_connection(("127.0.0.1", 8787), timeout=5)
s.sendall(b"POST /api/nope HTTP/1.1\r\nHost: x\r\nContent-Length: 5000\r\n\r\nab")
t0 = time.time()
s.settimeout(25)
try:
    data = s.recv(4096)
except socket.timeout:
    data = b"(nothing in 25 s)"
first = data.split(b"\r\n")[0].decode("latin1")
conn = next((line.decode("latin1") for line in data.split(b"\r\n") if line.lower().startswith(b"connection:")), "no connection header").lower()
closed = False
try:
    while True:
        if not s.recv(4096):
            closed = True
            break
except socket.timeout:
    pass
print("%.1fs %s | %s | closed by the server: %s" % (time.time() - t0, first, conn, "yes" if closed else "NO"))
s.close()
PROBE
)
case "$parked" in
  *"HTTP/1.1 404"*"connection: close"*"closed by the server: yes") ok "a stalled body on a path that is no function -> $parked";;
  *) bad "a stalled body on a path that is no function -> $parked";;
esac
json /api/heartbeat "{\"id\":\"$ID-after2\",\"leave\":true}" >/dev/null

# 5. As found: the test's heartbeat ids, the room record, the counted download.
for i in "$ID" "$ID-after" "$ID-after2"; do redis ZREM df:online "$i" >/dev/null; done
redis DEL "df:room:$R" "df:room:$ID" df:dl:total df:dl:DeepFlux10.0Setup.exe >/dev/null
s=$(body "$B/api/stats"); [ "$s" = '{"online":0,"downloads":null}' ] && ok "left as found: $s, keys $(redis DBSIZE)" || bad "not as found: $s, keys $(redis DBSIZE)"
rm -f /tmp/df-h.$$ /tmp/df-h2.$$
echo "== the runner's log since its start (one line per fault at most):"; journalctl -u deepflux-api -n 12 --no-pager -o cat | sed -E 's/^[0-9T:.Z-]+ //'
echo "-----"
if [ "$fail" = "0" ]; then echo "RUNNER CONTRACT VERIFIED ON THE VM"; else echo "RUNNER CONTRACT NOT VERIFIED"; fi
exit $fail
