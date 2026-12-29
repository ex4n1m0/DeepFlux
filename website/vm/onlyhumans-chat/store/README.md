# hub-store

The **chat mailbox** of Deeparzak's account server, on the owner's own
machine. The account server (`apps/tracker`) keeps what its hub routes need
— each peer's addresses, each room's host, each peer's inbox of sealed
envelopes, who is online — in a store it reaches over HTTPS. Until
2026-12-27 that store was a Redis hosted by Upstash, on a free allowance of
500,000 commands a month that ran out on the 27th, which took the Only
Humans Chat down with it. This service holds the same data in a **Redis
that listens on this machine only**, behind the VM's existing Caddy, and
answers **the same HTTP protocol** the account server already spoke — so the
account server's code did not change, only its two variables did.

Like `deeparzak-relay` next to it, this is one self-contained Node service:
**no packages, no build step** — only Node's built-in modules, plain
CommonJS, for the Node 20 on the VM.

## What it is

- **A gate in front of a Redis.** The Redis is not reachable from outside
  the machine. This service is the only way in, over HTTPS, with a bearer
  token.
- **Fifteen commands, the namespaces it is given.** Of everything Redis can
  do, only the commands the hub routes use pass — `get`, `set`, `del`,
  `expire`, `incrby`, `rpush`, `lrange`, `ltrim`, `lpop`, `lmpop`, `zadd`,
  `zrem`, `zremrangebyscore`, `zcard`, `scan` — and only on keys that start
  with one of this instance's namespaces: `dm1:` by default, the account
  server's hub (ADR-013 D4). `scan` must name one whole namespace (`room:*`);
  `incrby` serves the website's mail budgets (under `rl:`, see "A second
  instance"). A stolen token reaches this mailbox and nothing else: no other
  key, no configuration, no script, no flush.
- **Opaque.** The values are the peers' signed records and sealed
  envelopes. The service stores and returns them as it is told and never
  looks inside — as Upstash did not.
- **On disk.** The Redis keeps an append-only file (`appendfsync everysec`),
  so a restart loses at most a second of mail. Everything in it is
  short-lived by design (records 300 s, presence 300 s, a day's inbox), so
  there is nothing to back up.
- **Fails fast.** While its Redis is away the service answers **503** at
  once and reconnects on its own; it never holds a request waiting.
- **Cheap to refuse.** Nothing a stranger sends before a token is checked
  costs much: Node's own 16 KiB limit on a request's head stays, and a body
  is read only after the token. (For the same reason the account server
  sends this service its long commands as a body, not as a URL.)

## Running

```
node server.js
```

Configuration comes from the environment:

| variable | meaning |
|---|---|
| `HUB_STORE_TOKEN` | *required.* The bearer token, at least 32 characters. Make it with `openssl rand -hex 32`. The account server carries the same value. |
| `HUB_STORE_LISTEN` | `127.0.0.1:38117` by default (`[::1]:38117` for IPv6). Must be a loopback address: TLS is Caddy's work. |
| `REDIS_URL` | *required.* `redis://:<password>@127.0.0.1:6379`. Must name this machine; the process refuses any other. |
| `HUB_STORE_KEY_PREFIXES` | `dm1:` by itself. The key prefixes this instance serves, separated by commas — a second instance names another hub's keys (see the last section). What cannot be prefixes — a blank inside one, the same one twice, more than 32 — makes the process exit with 2. |

The process exits with a plain message when one of these is missing or
unsafe.

## HTTP API

Every request but `/healthz` needs `Authorization: Bearer <token>`; without
it the answer is `401 {"error":"Unauthorized"}`.

| request | answer |
|---|---|
| `GET /healthz` | `200 {"ok":true}` while the connection to the Redis is up, else `503 {"ok":false}`. No token needed, and it asks nothing of the Redis: it says whether the connection is up, so a stranger cannot put commands ahead of the account server's by asking it. |
| `POST /<command>` | One command, its arguments a JSON array of strings in the body: `["dm1:peer:…", "{…}", "EX", "300"]`. `200 {"result": …}`. **This is the form the account server uses with this service** — a registration's address list makes a long URL, and a body is read only after the token is checked. |
| `GET\|POST /<command>/<arg>/<arg>...?ARG=value&FLAG` | One command in the URL instead: the path segments are its arguments, then the query parameters (`?EX=300` is the two arguments `EX` and `300`; a bare `&NX` is one). Upstash's own form, which the account server keeps for its Upstash fallback. A request head longer than Node's 16 KiB is not taken. |
| `POST /pipeline` | Body: an array of commands, each an array of strings. They run in order; the answer is an array in the same order, `{"result": …}` per command, or `{"error": "…"}` for the one that failed — the rest still run. |

A request that breaks the rules — a command not listed above, a key outside
the namespaces, the wrong number of arguments, a malformed body — is refused with
`400 {"error":"…"}` (inside a pipeline: an `{"error"}` of its own). A body
over 4 MiB is `413`. When the Redis is away the answer is `503`.

Replies are plain JSON: `"OK"`, a number, a string, `null`, or an array of
them — the shapes `lib/hub-store.ts` of the account server reads.

**About `lmpop`.** A drain must not lose mail: read the box, then clear it,
is two commands, and a message pushed between them is deleted without being
delivered. So with this service the account server's drain is ONE command —
`LMPOP 1 <key> [LEFT] [COUNT n]` — which Redis 7 has and Ubuntu 22.04's
Redis 6 does not. The service makes it from two commands of its own run as
one transaction, and shapes the reply as LMPOP would: `[key, items]`, or
`null` on an empty list. (For its Upstash fallback the account server keeps
the two commands it always used.)

**About a refused command.** Inside a pipeline the service answers `200`
with an `{"error": …}` element for a command Redis refused — for want of
memory, with `maxmemory` and `noeviction` set. The account server treats
that as a failure of the whole pipeline: the sender is told, and the mail
stays with it to be sent again.

## Tests

```
node --test          # against the fake Redis in testing/fake-redis.js
```

Forty-nine tests over real sockets on 127.0.0.1 — thirty-seven in
`hub-store.test.js`, twelve in `hub-store-namespaces.test.js`: the protocol
command by command, every refusal, the failure behaviour (a Redis that goes
away, that never answers, that talks nonsense), that neither the token nor a
key nor a value ever reaches the log, and (in the second file) the second
namespace, `scan` and `incrby`. `npm test` is the same command.

On the machine it runs on, the same files run against the real Redis —
seventy-eight then:

```
HUB_STORE_TEST_REDIS_URL='redis://:<password>@127.0.0.1:6379/15' node --test
```

and leave their keys behind in database 15 of that Redis (`dm1:t:*`, and
`room:` / `peer:` / `inbox:` / `rl:` ones with their time-to-lives): flush
that database before a rerun if an earlier one was stopped early.

A second check lives with the account server — `apps/tracker`, file
`tests/hub-store-wire.test.ts`: its real store class against this real
service, answer for answer as the in-memory store. Given
`HUB_STORE_LIVE_URL` and `HUB_STORE_LIVE_TOKEN`, it runs once more against
the deployed service and removes what it wrote.

## Deployment (the VM `msp-relay`, 2026-12-27)

Recorded here because the next move of this service will need it.

```
apt-get install -y redis-server                  # Redis 6, 127.0.0.1 by default
# /etc/redis/redis.conf, at the end: requirepass, appendonly yes,
#   appendfsync everysec, maxmemory 96mb, maxmemory-policy noeviction
useradd --system --no-create-home --shell /usr/sbin/nologin hubstore
mkdir -p /opt/hub-store /etc/hub-store           # server.js + README.md; env (root:hubstore 0640)
cp hub-store.service /etc/systemd/system/ && systemctl enable --now hub-store
```

Caddy, one more site in `/etc/caddy/Caddyfile` (the certificate is Caddy's
to obtain, once the name resolves to this machine):

```
hub.deepflux.space {
    reverse_proxy 127.0.0.1:38117 {
        transport http {
            keepalive 10s
        }
    }
}
```

**The `keepalive 10s` matters.** Caddy keeps an idle connection to the
service for two minutes by default; the service ends its own idle
connections after 30 s. Whichever ends a connection first while the other is
about to reuse it turns the next request into a 502 — and a request with a
body is not retried. With Caddy at 10 s, the proxy always closes first.
(`keepalive` is the name Caddy 2.11 takes; it is the upstream idle-connection
timeout.)

No firewall rule: 80 and 443 were open (`staging-web-tls`) and Redis is not
reachable from outside.

The account server then carries two more variables, in place of the Upstash
pair, which stays as the fallback:

| variable | value |
|---|---|
| `DM1_HUB_STORE_URL` | `https://hub.deepflux.space` |
| `DM1_HUB_STORE_TOKEN` | the token from `/etc/hub-store/env` |

**Back to Upstash:** promote the account server's previous deployment, or
remove those two variables and deploy again — `lib/hub-store.ts` falls back
to `DM1_UPSTASH_REDIS_REST_URL` / `_TOKEN` by itself. Nothing in Redis needs
moving: it holds minutes of records and at most a day of undelivered mail.

## A second instance: the OnlyHumans website's hub (2026-12-27)

The website (onlyhumans.deepflux.space, www.deepflux.space) has a hub of its
own — the seven routes `api/reg`, `lookup`, `room`, `inbox`, `presence` of
the OnlyHumans site — which had been writing to the SAME Upstash database
with bare keys (`peer:`, `room:`, `inbox:`, `rl:`, `presence`) since the
account server joined it. When the allowance ran out, the website's rooms
went down with the chat, and stayed down after the account server left:
Upstash answered the website `400 ERR max requests limit exceeded` on most
requests. The website now runs this same program as a **second instance**,
apart from the first in every way that matters:

| | the account server's instance | the website's instance |
|---|---|---|
| unit | `hub-store.service` | `hub-store-oh.service` |
| program | `/opt/hub-store/server.js` | `/opt/hub-store-oh/server.js` |
| environment | `/etc/hub-store/env` | `/etc/hub-store-oh/env` |
| runs as | `hubstore` | `hubstore-oh`, a user of its own that sees no process but its own |
| listens | `127.0.0.1:38117` | `127.0.0.1:38118` |
| Redis | `127.0.0.1:6379` (`redis-server.service`) | `127.0.0.1:6380` (`redis-server@oh.service`, run as `redis-oh`; config `/etc/redis-oh/redis-oh.conf`, data `/var/lib/redis-oh/`, log `/var/log/redis-oh/redis-oh.log`) |
| namespaces | `dm1:` — the default | `peer:,room:,inbox:,rl:,presence` (`HUB_STORE_KEY_PREFIXES`) |
| name | `hub.deepflux.space` | `oh-hub.deepflux.space` |
| token | its own | its own |

**Its own Redis, not a second database of the first one's.** The website's
inbox route is open to anyone holding a libp2p key: one request may push 16
envelopes of up to 64 KB each, to any inbox. A stranger filling a Redis
that `maxmemory … noeviction` shares with the account server would make it
refuse the account server's writes too. In a Redis of its own
(`maxmemory 64mb`) that flood costs the website its own mailbox and nothing
else.

**What a flood costs, and how to undo it.** A letter may be up to 64 K
characters and a request carries sixteen, and until the evening of
2026-12-27 the per-sender throttle keyed on a sender id the caller chose: so
about twenty requests filled the 64 MB, and with `noeviction` every write of
the website's hub (registration, room, inbox, presence) answered 500 until
the inboxes expired, a day later. Redis still lets `EXPIRE` through when it
is full (read off the VM's Redis 6.0.16 on 2026-12-27: `rpush` is refused,
`expire` and `ltrim` are not), so nothing outlives its time. The account
server's store is another Redis and does not feel it. To clear it at once,
on the VM:

```
REDISCLI_AUTH="$(sed -n 's#^REDIS_URL=redis://:\([^@]*\)@.*#\1#p' /etc/hub-store-oh/env)"
export REDISCLI_AUTH
redis-cli -p 6380 info memory          # used_memory_human against maxmemory_human
redis-cli -p 6380 flushall             # records return as the apps re-register; waiting letters are lost
journalctl -u hub-store-oh | grep 'refused a command'   # how a full Redis shows
```

**The hole is closed in the website's inbox route (2026-12-27, evening).**
The sender there is now the peer id its signing key derives, and one request
carries one sender — so the throttle and two byte budgets are per key: 8 MB
per sender in an hour of the clock, and 32 MB for the whole hub in today and
yesterday together (both changeable in the site's environment; a push over
either is answered 429, which the apps take as "later"). A box lives 24 h
from its first letter, and later letters join that life — so no letter is
older than a day, mail can hold no more than the day's budget, and half of
the 64 MB stays free for the rest of the hub. The budgets are counters per
stretch of time, charged before the letters are stored and taken back when a
push does not go on; the route keeps them with `incrby`, which this service
passes since the same evening. The site's client code is deployed after
this program is.

**`HUB_STORE_KEY_PREFIXES`** names what an instance serves (see Running).
Unset it is `dm1:`, so the account server's instance is unchanged by this.

**`scan`** passes because the website's presence route counts live rooms
with it (`SCAN 0 MATCH room:* COUNT 1000`, once per page view of the site's
live counter). It is taken only with a MATCH pattern that is one whole
namespace followed by `*`, and a COUNT of at most 1000: it lists one hub's
keys and nothing else, and asks Redis for at most 1000 buckets a page. What
it hands the website's token is therefore every key NAME of the website's
hub — room ids, peer ids, the random presence tokens — and never a value:
the live room count is made of exactly that. The route pages through the
scan and stops after twenty pages or a second and a half; a walk that has
not ended by then answers no room count, rather than a partial one.

**How the website reaches it.** `api/_hub-store.ts` of the OnlyHumans site
picks the store by the first complete pair of variables, as `lib/hub-store.ts`
does here: `HUB_STORE_URL` / `HUB_STORE_TOKEN` (this service; single commands
as a body) before `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN`
(Upstash, the fallback). It also writes every argument out as a string —
the website's presence route sent a bare number, which Upstash took and this
service refuses. The Upstash database `onlyhumans-hub` was deleted on
2026-12-27, after a look at what it held (two old inbox lists of the account
server's hub, `dm1:inbox:*`), and its two variables were taken out of the
Vercel project `only-humans`: since then this service is the website's only
store, and nothing is left to fall back to. Rollback is to promote the
site's previous deployment, not to go back to Upstash. Nothing in either
Redis needs moving.

### Deployment of the second instance (the VM `msp-relay`, 2026-12-27)

```
# Its own Redis, under a user of its own. The distro's template unit
# redis-server@.service takes /etc/redis/redis-<name>.conf and runs as redis,
# the account server's Redis's user; /etc/redis, /var/lib/redis and
# /var/log/redis admit `redis` only. So this one has places of its own, and a
# drop-in for its instance names them and its user.
useradd --system --user-group --no-create-home --home-dir /var/lib/redis-oh \
        --shell /usr/sbin/nologin redis-oh
install -d -m 750 -o root     -g redis-oh /etc/redis-oh
install -d -m 700 -o redis-oh -g redis-oh /var/lib/redis-oh
install -d -m 2750 -o redis-oh -g adm     /var/log/redis-oh
# /etc/redis-oh/redis-oh.conf (root:redis-oh 0640): the distro's defaults with
#   port 6380, pidfile /run/redis-oh/redis-server.pid,
#   logfile /var/log/redis-oh/redis-oh.log, dir /var/lib/redis-oh — then, at
#   the end: bind 127.0.0.1 ::1, requirepass <its own>, appendonly yes,
#   appendfsync everysec, maxmemory 64mb, maxmemory-policy noeviction
# /etc/systemd/system/redis-server@oh.service.d/own-user.conf: the text
#   redis_unit_text prints in install-oh-instance.sh (User, Group, ExecStart,
#   and ReadWritePaths reduced to the three places above)
systemctl enable --now redis-server@oh

# The tests against that Redis, before anything serves from it (in this
# directory, uploaded with its tests):
HUB_STORE_TEST_REDIS_URL='redis://:<password>@127.0.0.1:6380/15' node --test

# A user of its own: the account server's instance runs as hubstore, and
# this one is to read neither that instance's environment file nor its
# processes.
useradd --system --user-group --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin hubstore-oh

# The service: this directory's files in /opt/hub-store-oh; the unit
#   hub-store.service with its three paths, redis-server@oh.service,
#   User=hubstore-oh, Group=hubstore-oh and — after ProtectHome=true —
#   ProtectProc=invisible and ProcSubset=pid; the environment in
#   /etc/hub-store-oh/env (root:hubstore-oh 0640)
systemctl enable --now hub-store-oh
```

**`install-oh-instance.sh` does all of the above, and is how an update is
made.** Upload this directory to the VM as `/tmp/hub-store-oh-src` and run
`sudo bash -s -- <the account that uploaded it> < install-oh-instance.sh`.
It is idempotent — a rerun keeps the password and the token the site already
knows, leaves the Redis alone unless its configuration is missing or its
unit's drop-in has changed, and restarts the service only when the program,
the unit or the environment file's group changed — and its order is its
safety. It takes the upload only
when it is the uploading account's own (in `/tmp` anyone may have made a
directory of that name first) and reads it once into a place only root can
reach; installs the program's files; runs the tests on the VM against the
real Redis (database 15) and stops unless they exit 0 with the whole suite;
starts a **trial** of the installed program under the unit it is to run
under — another port, a token made for the trial, database 15 — and stops if
it does not answer or if any of its checks shows something not intended; and
only then makes the unit again and touches the service. The unit is made
from `hub-store.service` every time, and the Redis's drop-in is written every
time: a change to either belongs in that script, not in the installed file.
It prints no password and no token, and puts none
on a command line, where any account on the machine could read it (curl
takes its header from a file only root can read). Whatever ends a run — an
error, a signal — takes the trial with it. Before it changes anything it
keeps the unit and the program as they were, and the ownership of the files,
in `/root/hub-store-oh-before-<time>/`, where its logs go too — that is the
way back: copy the two files to where they were, then `systemctl
daemon-reload && systemctl restart hub-store-oh`.

**A user of its own, and no view of the rest of the machine (2026-12-27).**
Until the afternoon of that day both instances ran as `hubstore`, and
`/etc/hub-store-oh` was readable by it: whichever of the two had been taken
over could have read the other's environment file — its token, its Redis
password — and every process's command line. Now the second instance runs as
`hubstore-oh`, `/etc/hub-store-oh` is `root:hubstore-oh 0750`, and its unit
carries `ProtectProc=invisible` and `ProcSubset=pid`: from inside the
service, `/proc` holds its own processes and no other user's — a command line
can carry a token — nor `/proc/meminfo` and the like. The script checks each
of these on every run, from inside the unit and as the users concerned: as
`hubstore-oh`, `/proc` shows the service, the one looking, and nothing else
(130 processes ran on the machine the day this was measured); `/proc/meminfo`
and the account server's command line are not there; `hubstore` cannot read
`/etc/hub-store-oh/env`; `hubstore-oh` cannot read `/etc/hub-store/env`; and
neither can write into the other's program directory. Outside the unit, for
contrast, any user can read any command line — as on any Linux machine by
default.

**A Redis under a user of its own (2026-12-27, later that day).** Until then
both Redis processes ran as `redis` (`redis-server` and `redis-server@oh`):
one account for both, so a takeover inside either reached the other's data
directory and configuration. Now the website's Redis runs as `redis-oh`, and
has places of its own, since the distro's admit `redis` only: the
configuration `/etc/redis-oh/redis-oh.conf` (`root:redis-oh 0640` — not the
Redis's own to rewrite), the data `/var/lib/redis-oh/` (`redis-oh 0700`),
the log `/var/log/redis-oh/redis-oh.log` (`redis-oh:adm`, as the distro's
log directory is `redis:adm`), and `/run/redis-oh`. The distro's template
unit is unchanged; `/etc/systemd/system/redis-server@oh.service.d/own-user.conf`
names the user and the configuration for this instance, and replaces the
template's writable places with these three — `/etc/redis` and the account
server's directories are not writable from inside. The password, the port and
the data were kept. Measured on the VM after the switch: as `redis`, this
Redis's configuration, data directory and log are not to be read, nor its
process signalled; as `redis-oh`, the same against the account server's
Redis; from inside the unit, its own configuration directory, `/etc/redis`
and the account server's data directory can be neither written nor listed.
The script checks the first two rows on every run. What was there before is
kept in `/root/redis-oh-before-20261227-092339/` (the configuration, the
data, the log); the way back is the template without the drop-in, and those
files back under `/etc/redis` and `/var/lib/redis/oh` as `redis`.

One moment of it: a request that reaches the store in the second its Redis
restarts is answered 503 (`the store is unavailable`; its log: `answered 503:
its Redis is not reachable`). The store reconnects on its own — within a
second when this was measured — and a check that follows a Redis restart
must wait for that.

**Caddy's admin endpoint, closed (2026-12-27).** Until the morning of that
day Caddy's admin API listened on `127.0.0.1:2019` with no restriction, and
answered every local account (read: HTTP 200 as `hubstore-oh`). A process
taken over on the VM could therefore re-route a site — the account server's
as well as the website's — and so capture the other instance's token,
whatever the user split above closes. It now listens on a Unix socket,
`admin unix//run/caddy/admin.socket`, in a directory only Caddy and root can
reach (`/run/caddy`, `caddy:caddy 0750`, made at every boot by
`/etc/tmpfiles.d/caddy-admin.conf`). Measured after the change: nothing
listens on port 2019; over the socket, root and `caddy` are answered (200)
and `hubstore`, `hubstore-oh` and `redis` are not; `systemctl reload caddy`
works, as it takes the address from the configuration; the four sites answer
as before, and both stores `{"ok":true}`. The switch itself had to be posted
to the old address (`caddy reload … --address 127.0.0.1:2019`), since the new
configuration names an endpoint that was not listening yet. The Caddyfile as
it was is in `/root/caddy-admin-20261227-084802/`.

**A blank `HUB_STORE_KEY_PREFIXES` is the default.** Unset, empty or blank,
the variable means `dm1:` — right for the account server's instance, and
wrong for this one: were the variable blanked here, the service would start
and refuse every key of the site. The script's last check asks the store,
with the token the site has, for a count; a refused command there is not a
count, and fails the run.

Caddy, one more site. The name is an A record to this machine in the Vercel
DNS of `deepflux.space`; the zone's wildcard record answers every other name
with Vercel's address, so the record must exist before Caddy asks for the
certificate. Were it removed later the name would fall back to that wildcard:
the site's calls would then fail at TLS, since Vercel holds no certificate
for the name, and the token would not be sent.

```
oh-hub.deepflux.space {
    reverse_proxy 127.0.0.1:38118 {
        transport http {
            keepalive 10s
        }
    }
}
```
