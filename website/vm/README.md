# DeepFlux API runner (the four functions that used to run on Vercel)

`deepflux.space` was a Vercel project: static pages plus four small server
functions in `website/api/` (`download.js`, `heartbeat.js`, `room.js`,
`stats.js`). Vercel is no longer an option for it. The static files are on the
VM and Caddy serves them; this folder is the part that was missing: a small
Node process that runs those **same four function files, byte-identical**,
against a Redis on the VM instead of Upstash.

## How it works

- `runner.js` listens on `127.0.0.1:8787` and exposes exactly `/api/download`,
  `/api/heartbeat`, `/api/room` and `/api/stats`. Caddy forwards `/api/` to it.
  It gives each function the `req` and `res` it had on Vercel (`req.query`,
  the raw `req.body`, `res.status/send/json/redirect`) and enforces the old
  platform limits: 64 KiB bodies, 15 s per call. The 15 s start as soon as the
  request's headers are in, not after its body: a client that sends the
  headers and then withholds its body is cut off like any other slow call (it
  gets the 500), and its function never runs.
- The functions only ever talk to Redis through Upstash's REST API. At start
  the runner replaces the global `fetch()` once and answers requests to
  `UPSTASH_REDIS_REST_URL` itself: it checks the token, allows only the eight
  commands on `df:*` keys, runs them on the local Redis over a plain RESP2
  connection and replies in Upstash's format. Nothing leaves the machine, and
  that is enforced rather than assumed: the functions also accept the
  `KV_REST_API_*` names, so with only that pair set the runner refuses to
  start (see the environment file below).
- Two limits that are not Vercel's, for a Redis that is small and never
  evicts. A `SET` must carry an expiry (`room.js` always sends one). And the
  per-file download counters `df:dl:<file>`, which never expire, are capped at
  64 distinct names per process: a new name past the cap is not stored, while
  the lifetime total `df:dl:total` and the redirect go on as before.
- No npm dependencies, no build step. Node 20 built-ins only.

**Why the function files are untouched:** they contain the hard-won behaviour
(the download regex that accepts both brand spellings, the `SET … NX` that
never clobbs a live room host, the `x-forwarded-for` handling) and the pin to
`*.upstash.io`. Porting them would mean re-testing all of that. Giving them the
platform they were written against keeps them exactly as deployed, so the same
files can go back to Vercel unchanged.

## Files here

| File | What it is |
| --- | --- |
| `runner.js` | The service. |
| `runner.test.js` | `node --test runner.test.js`. No network: an in-process fake Redis, and the real function files from `../api`. |
| `deepflux-api.service` | systemd unit for the runner. |
| `caddy-block.txt` | The site block for Caddy. |
| `caddy-block-www.txt` | The block for `www.deepflux.space`: one permanent redirect to the apex. |
| `redis-deepflux.conf` | Config of the dedicated Redis instance. Written for Redis 6.0.16, the version on the VM. |
| `redis-deepflux-memory.conf` | A systemd drop-in that caps the memory of that instance. |
| `README.md` | This file. |
| `vm-deepflux-install.sh` | Steps 1–5 of "First install" in one go, with no prompt. The two secrets are made on the VM and never printed; a re-run keeps them. |
| `vm-deepflux-loopback-check.sh` | The runner's contract, read on the VM against `127.0.0.1:8787`: the four functions, what is not served, a body too large, a body that never finishes. Leaves Redis as it found it. |
| `upstash-counters-2026-12-28.txt` | What the old Upstash store held when it was deleted: every per-file download count and the lifetime total (556). A record only; nothing reads it. |

## Where the site lives (since 2026-12-27, 15:47 UTC)

| What | Where |
| --- | --- |
| The pages, and the four functions with their counters | This machine: the site block below, `/opt/sites/deepflux/` and the runner. |
| The two installers (`DeepFlux10.0Setup.exe`, 500 MB; `DeepFlux-1.4.16-Android.apk`, 213 MB) | Vercel's edge, as `dl.deepflux.space`: the project `deep-flux`'s production deployment, the one that served the whole site until that day. The site block sends `/deepflux/*.exe` and `/deepflux/*.apk` there. |
| `deepflux.space` | An A record to this machine (`rec_69c1b1694a753a80e46fa8b1`). |
| `www.deepflux.space` | An A record to this machine (`rec_ab4920dd121b8f2af1a6fda5`); the block there answers one permanent redirect to the apex, as the old platform did by default. |
| `dl.deepflux.space` | A CNAME to `cname.vercel-dns.com.` (`rec_8b55be20e70fa5a1852e0373`), a domain of the project `deep-flux`, so it follows its production deployments. |

Why the installers are not here: this machine's included traffic is 1 GB a
month, and the site counts about 120 downloads a month — served from here
they would have used the allowance up in a day. Vercel's plan includes a
terabyte, and the files were already in that deployment, so nothing was
uploaded or built: only the name was added. The count is still made here:
the Download buttons call `/api/download` on this site, and the 302 it
answers lands on the rule that sends the file to the edge.

`dl.deepflux.space` is the same deployment, so it also answers the pages
and the old `/api/*` functions under that name. Nothing links to them; they
are left as they are.

## Layout on the VM

| Path | Content |
| --- | --- |
| `/opt/deepflux-api/api/` | Copies of the four function files, **byte-identical** to `website/api/*.js`. |
| `/opt/deepflux-api/vm/` | This folder. |
| `/etc/deepflux-api/env` | Environment file, `root:root`, mode `0600`. |
| `/etc/redis-deepflux/redis-deepflux.conf` | The Redis config, in a folder of the instance's own: folder `root:redis-deepflux` `0750`, file `root:redis-deepflux` `0640`, since it holds the password. |
| `/var/lib/redis-deepflux/` | Redis data, owned by `redis-deepflux`, mode `0700`. |
| `/run/redis-deepflux/` | Run directory of the Redis instance, created by systemd at each start. Holds its pid file. |
| `/etc/systemd/system/redis-server@deepflux.service.d/` | Drop-ins for the Redis instance's unit: the one that runs it as `redis-deepflux` (step 4 below) and `memory.conf`. |
| `/etc/systemd/system/deepflux-api.service` | The unit. |
| `/opt/sites/deepflux/` | Static site root, served by Caddy (not from this folder). **Only the site's own files go there**: no dotfiles (`.gitignore`, `.vercelignore`, `.vercel/`), no `vm/`, no `api/`. Caddy answers 404 for dotfiles and never serves `api/` (see `caddy-block.txt`), but they must not be put there in the first place. The installers are not here any more either (see "Where the site lives"). |

Both `/opt/deepflux-api` folders are owned by `root`, directories `0755`, files
`0644`: the service user can read its code but not change it.

The environment file:

```
UPSTASH_REDIS_REST_URL=https://deepflux-vm.upstash.io
UPSTASH_REDIS_REST_TOKEN=<random>
DEEPFLUX_REDIS_URL=redis://:<password>@127.0.0.1:6381/0
PORT=8787
```

- `UPSTASH_REDIS_REST_URL` is never contacted. It only has to pass the
  functions' own pin (`https:` and a host ending in `.upstash.io`), which tells
  them Redis is configured. Write it exactly like this: no trailing slash.
- `UPSTASH_REDIS_REST_TOKEN` is checked by the runner, not by Upstash. Any
  random string (`openssl rand -hex 32`); the functions send it and the runner
  compares it in constant time. With no token at all (neither this one nor
  `KV_REST_API_TOKEN`) the functions answer "not configured" and nothing is
  counted; the runner says so in one line at start.
- **Never set `KV_REST_API_URL` or `KV_REST_API_TOKEN` here.** The functions
  accept those names too (the Vercel Marketplace integration sets them), but
  the runner's adapter is keyed on `UPSTASH_REDIS_REST_URL`. With only the
  `KV_REST_API_*` pair nothing would be wrapped, and the functions would call
  the real Upstash over the internet. The runner refuses to start on that pair,
  with one line in the journal that names the variables (never their values).
- `DEEPFLUX_REDIS_URL` is where the data really goes. The password is the
  `requirepass` of `redis-deepflux.conf`. Keep the password hex: in a URL,
  characters such as `@ : / # %` must be percent-encoded.
- `PORT` is optional (default `8787`). The runner binds `127.0.0.1` only and
  refuses anything else.

Optional: `DEEPFLUX_FUNCTION_TIMEOUT_MS` (default `15000`) and
`DEEPFLUX_REDIS_TIMEOUT_MS` (default `3000`, how long one Redis command may
wait before the functions' own fallbacks take over).

## First install

In one go: pack `api/` and `vm/` (`tar czf deepflux-vm.tgz api vm`, from
`website/`), copy the tarball to the VM as `/tmp/deepflux-vm.tgz`, and run
`vm-deepflux-install.sh` there as root. It does steps 1–5 below with no
prompt — the two secrets are made on the VM, written where only the right
reader gets them, and never printed; a re-run keeps them — checks that the
installed function files are byte-identical, and then runs the tests on the
VM's Node. Step 6 is not in it, on purpose (the script's header says why).
The first install went this way, on 2026-12-27. The same steps by hand:

```sh
# 1. A service user with no shell and no home.
sudo useradd --system --no-create-home --shell /usr/sbin/nologin deepflux-api

# 2. Code. Run from website/ in the repository.
sudo mkdir -p /opt/deepflux-api/api /opt/deepflux-api/vm /etc/deepflux-api
sudo install -o root -g root -m 0644 api/download.js api/heartbeat.js api/room.js api/stats.js /opt/deepflux-api/api/
sudo install -o root -g root -m 0644 vm/runner.js vm/runner.test.js vm/README.md vm/redis-deepflux-memory.conf /opt/deepflux-api/vm/
sudo chmod 0755 /opt/deepflux-api /opt/deepflux-api/api /opt/deepflux-api/vm
(cd /opt/deepflux-api/api && sha256sum *.js)        # must equal the sha256sum of website/api/*.js

# 3. Environment file.
sudo install -o root -g root -m 0600 /dev/null /etc/deepflux-api/env
sudoedit /etc/deepflux-api/env                        # the four lines above

# 4. Redis. The VM runs Redis 6.0.16; redis-deepflux.conf is written for it.
#    The instance runs the way the "oh" instance on the same machine does:
#    through the stock template unit redis-server@.service, as its own user,
#    from a folder of its own, with its log in the journal.
sudo groupadd --system redis-deepflux
sudo useradd --system --no-create-home --shell /usr/sbin/nologin -g redis-deepflux redis-deepflux   # as redis-oh was created: compare with `id redis-oh`
sudo install -d -o root -g redis-deepflux -m 0750 /etc/redis-deepflux
sudo install -o root -g redis-deepflux -m 0640 vm/redis-deepflux.conf /etc/redis-deepflux/redis-deepflux.conf
sudoedit /etc/redis-deepflux/redis-deepflux.conf   # replace the placeholder on the requirepass line
grep -c '^requirepass REPLACE_WITH' /etc/redis-deepflux/redis-deepflux.conf    # must print 0, before the first start
sudo install -d -o redis-deepflux -g redis-deepflux -m 0700 /var/lib/redis-deepflux
# The drop-in that runs the instance as redis-deepflux (the [Service] block below it).
sudo install -d /etc/systemd/system/redis-server@deepflux.service.d
sudo install -o root -g root -m 0644 /dev/null /etc/systemd/system/redis-server@deepflux.service.d/deepflux.conf
sudoedit /etc/systemd/system/redis-server@deepflux.service.d/deepflux.conf
# The memory ceiling of the instance (header of redis-deepflux-memory.conf).
sudo install -o root -g root -m 0644 vm/redis-deepflux-memory.conf /etc/systemd/system/redis-server@deepflux.service.d/memory.conf
sudo systemctl daemon-reload
sudo systemctl enable --now redis-server@deepflux
systemctl is-active redis-server@deepflux          # active
systemctl show redis-server@deepflux -p MemoryMax -p MemoryHigh
# MemoryMax=134217728
# MemoryHigh=104857600

# 5. The runner. First make sure where Node is: the unit names /usr/bin/node.
sudo sh -c 'command -v node'                        # must print /usr/bin/node; anything else: change ExecStart in vm/deepflux-api.service first
sudo install -o root -g root -m 0644 vm/deepflux-api.service /etc/systemd/system/deepflux-api.service
sudo systemctl daemon-reload && sudo systemctl enable --now deepflux-api
systemd-analyze security deepflux-api.service       # lists the hardening, as systemd sees it
sudo systemctl status deepflux-api --no-pager       # active (running)
journalctl -u deepflux-api -n 20 --no-pager         # "listening on http://127.0.0.1:8787"

# 6. Caddy: add the block from vm/caddy-block.txt with the tool that manages
#    the site blocks, then validate and reload. Every change in it is marked
#    "MUST pass `caddy validate`": none of it could be run through Caddy on
#    the machine it was written on. The block at its end (downloads while the
#    runner restarts) is commented out on purpose; its comment says how to
#    turn it on.
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
```

The drop-in for the Redis instance (`deepflux.conf` in step 4):

```
[Service]
User=redis-deepflux
Group=redis-deepflux
ExecStart=
ExecStart=/usr/bin/redis-server /etc/redis-deepflux/redis-deepflux.conf --supervised systemd --daemonize no
ReadWritePaths=
ReadWritePaths=/etc/redis-deepflux
ReadWritePaths=/var/lib/redis-deepflux
ReadWritePaths=-/run/redis-deepflux
```

Nothing in this step is validated on the machine this folder was written on:
the commands that prove each file on the VM are at the end, under "Not
validated on the machine this was written on".

**The lifetime counter `df:dl:total` starts at zero** on the VM. Upstash still
holds the old number, and nothing copies it automatically. To carry it over,
read `df:dl:total` in the Upstash console and set it here before the switch.
(It was done, with 553: see "Open items for the owner". The old store no
longer exists — deleted on 2026-12-28, the day after the switch — and what
it held at the end is kept in `upstash-counters-2026-12-28.txt` here.)

The Redis password must not land in the shell history, so it is typed into a
file that only root can read, with an editor (not with `echo`), and the file
is deleted as soon as it has been read:

```sh
sudo -i
install -m 0600 /dev/null /root/redis-password
nano /root/redis-password                         # the password on the first line; save
read -r PW < /root/redis-password || true         # read answers 1 at a missing final newline: the password is read all the same
rm /root/redis-password
REDISCLI_AUTH="$PW" redis-cli -p 6381 SET df:dl:total <number from Upstash>
unset PW
exit
```

(The per-file counters `df:dl:<file>` can be carried the same way; only the
total is shown on the site.)

## Releasing a change

| What changed | On the VM | Then |
| --- | --- | --- |
| A function file (`website/api/*.js`) | Copy it to `/opt/deepflux-api/api/`, byte-identical, `root:root 0644` | `sudo systemctl restart deepflux-api` |
| `runner.js` | Copy this folder to `/opt/deepflux-api/vm/` | Run the tests there (below), then restart the service |
| `deepflux-api.service` | `/etc/systemd/system/deepflux-api.service`, `root:root 0644` | `sudo systemctl daemon-reload && sudo systemctl restart deepflux-api` |
| `redis-deepflux.conf`, `redis-deepflux-memory.conf` | The paths in the layout table | `sudo systemctl daemon-reload && sudo systemctl restart redis-server@deepflux` |
| `caddy-block.txt` | The Caddyfile, with the tool that manages the site blocks | `sudo caddy validate ...`, then `sudo systemctl reload caddy` |
| Static pages | `/opt/sites/deepflux/` | Nothing to restart |

The tests on the VM (no network, no real `.env`, nothing written):

```sh
cd /opt/deepflux-api/vm && node --test runner.test.js     # expect "fail 0"
```

The suite was written against Node 20 built-ins but was run on Node 26 under
Windows while it was built. Run it once on the VM after copying.

## Verify from outside

```sh
# The download, hop by hop. Use a file name that exists. Since 2026-12-27
# the file itself is served by the edge network (dl.deepflux.space) and only
# the count is made here; a HEAD is never counted, and only the first hop is.
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' 'https://deepflux.space/api/download?f=DeepFlux10.0Setup.exe'
# 302 https://deepflux.space/deepflux/DeepFlux10.0Setup.exe
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' 'https://deepflux.space/deepflux/DeepFlux10.0Setup.exe'
# 302 https://dl.deepflux.space/deepflux/DeepFlux10.0Setup.exe
curl -sI https://dl.deepflux.space/deepflux/DeepFlux10.0Setup.exe | grep -i '^content-length'
# content-length: 524403836      (the Android one: 222929922)
curl -sL -r 0-1048575 -o /dev/null -w '%{http_code}, %{size_download} bytes, %{num_redirects} redirects\n' \
  'https://deepflux.space/api/download?f=DeepFlux10.0Setup.exe'      # 206, 1048576 bytes, 2 redirects

# A name outside the function's pattern: 400, and nothing counted.
curl -s -w ' %{http_code}\n' 'https://deepflux.space/api/download?f=../etc/passwd'   # bad file 400

# Counters as numbers (nulls mean the functions see no Redis).
curl -s https://deepflux.space/api/stats                  # {"online":0,"downloads":1}

# A heartbeat and its leave: both ok, and the count goes up then back down.
curl -s -X POST https://deepflux.space/api/heartbeat -H 'content-type: application/json' -d '{"id":"check-1","v":"0","os":"test"}'
curl -s -X POST https://deepflux.space/api/heartbeat -H 'content-type: application/json' -d '{"id":"check-1","leave":true}'

# CORS preflight: 204 with access-control-allow-origin: *
curl -s -i -X OPTIONS https://deepflux.space/api/heartbeat

# The function source is not downloadable: 404 "not found".
curl -s -w ' %{http_code}\n' https://deepflux.space/api/download.js

# Static headers, and that nothing with an installer's suffix is served here.
curl -sI https://deepflux.space/deepflux/ | grep -iE 'cache-control|strict-transport-security|^server'
# Cache-Control: public, max-age=0, must-revalidate
# Strict-Transport-Security: max-age=63072000
# Server: Caddy
curl -s -o /dev/null -w '%{http_code}\n' https://deepflux.space/deepflux/does-not-exist.exe    # 302

# The Caddy edge rules. HSTS on an API answer too:
curl -sI https://deepflux.space/api/stats | grep -i '^strict-transport-security'
# A body over the edge limit (128 KiB) never reaches the runner:
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://deepflux.space/api/heartbeat \
  -H 'content-type: application/json' --data-binary "$(head -c 200000 /dev/zero | tr '\0' a)"      # 413
# (The installer is not compressed on the fly any more: it is not served
# from here at all. The edge answers it from its cache, 206 to a range.)
# The two static guards, with a probe of each (removed again at once). These
# lines are the PROOF of the dotfiles rule - a validation is not ("Traps met"):
echo probe | sudo tee /opt/sites/deepflux/.probe >/dev/null
sudo mkdir -p /opt/sites/deepflux/api && echo probe | sudo tee /opt/sites/deepflux/api/probe.txt >/dev/null
curl -s -o /dev/null -w '%{http_code}\n' https://deepflux.space/.probe                              # 404
curl --path-as-is -s -o /dev/null -w '%{http_code}\n' 'https://deepflux.space/x/../api/probe.txt'   # 404
curl -s -o /dev/null -w '%{http_code}\n' 'https://deepflux.space/api%2Fprobe.txt'                   # 404
sudo rm -r /opt/sites/deepflux/.probe /opt/sites/deepflux/api
find /opt/sites/deepflux -iname 'api*'        # must print nothing: `hide api` would hide such a file
```

Right after a record changes, a resolver that still holds the old answer
sends these checks to the old platform — where they pass too, for another
reason. Pin the names until the record is old (`--resolve
deepflux.space:443:136.67.243.194`, the same for `www.deepflux.space`) and
read the `Server` header back: it must say `Caddy`.

On the VM:

```sh
systemctl status deepflux-api redis-server@deepflux
journalctl -u deepflux-api -n 50 --no-pager          # one line per failure, never a body or a token
journalctl -u redis-server@deepflux -n 50 --no-pager # the Redis instance logs to the journal as well
```

For `redis-cli -p 6381` on the VM, read the password the way shown under the
lifetime counter above: from a mode-600 file, never on a command line.

The log says `redis: ready` once the connection to Redis is up, and
`redis: back online` after any outage.

## Open items for the owner

- **No rate limit.** The Redis memory is bounded now (64mb of data, a 128M
  ceiling on the process, 64 per-file counter names per process, room records
  that live 120 s), but the requests themselves are not: anyone can still keep
  the runner and Redis busy, call after call. No Caddy rate limit was set,
  because the owner's app calls these routes at rates nobody here knows, and a
  wrong limit would break the app. Before setting one (`rate_limit` in the
  `handle @api` block of `caddy-block.txt`, or in front of the site), measure:
  enable Caddy's access log for a week and read how often the app really calls
  `/api/heartbeat` and `/api/room`.
- **The per-file counter budget can be used up.** The 64 names are first come,
  first served: 64 made-up file names, asked for early in the life of a
  process, use them up, and the real per-file counters are then no longer
  stored until the next restart. The lifetime total `df:dl:total` is never
  capped, and only it is shown on the site. A tighter rule (store a per-file
  counter only for a file that exists under `/deepflux/`) would need the list
  of the real files in the runner.
- **Downloads while the runner restarts.** The block at the end of
  `caddy-block.txt` is on. Its live behaviour was read back at the switch on
  2026-12-27 (the three checks under "Validated on the VM", 7).
- **Where the installers are served from — decided on 2026-12-27 evening.**
  The pages and the count are on this machine; the two installers (500 MB
  and 213 MB) are served by Vercel's edge as `dl.deepflux.space`, inside
  the hosting plan's included terabyte a month. Served from here they would
  have used up the machine's included traffic (1 GB a month) in a day. See
  "Where the site lives".
- **The lifetime counter was carried over by hand** at the switch (553, on
  2026-12-27 at about 15:49 UTC). Downloads counted on the old platform in
  the minutes around it are not in the number. The old store read 556 just
  before it was deleted the next day (its last command had come forty
  minutes before the switch); its per-file counts, which were not carried
  (only the total is shown), are in `upstash-counters-2026-12-28.txt`.
- **`hide api` in Caddy** also hides any site file or folder whose name starts
  with "api". There is none today; keep it that way.

## Validated on the VM (2026-12-27), and what is still open

`runner.js` and its tests were written and run on Node 26 under Windows, which
has no Caddy, systemd or Redis. Each of these was then run on the VM after the
first install (Ubuntu 22.04, Node 20.20.2, Caddy 2.11.9, systemd 249, Redis
6.0.16), with the result noted under it. Run one again after a change that
touches it: either it prints what is given here, or something is wrong.

1. **Node 20 and the runner**

   ```sh
   cd /opt/deepflux-api/vm && node --test runner.test.js     # expect "fail 0"
   sudo /opt/deepflux-api/vm/vm-deepflux-loopback-check.sh    # ends "RUNNER CONTRACT VERIFIED ON THE VM"
   ```

   On 2026-12-27: `# tests 91 # pass 91 # fail 0`. The contract read back
   true twice: before the syscall filter was added to the unit, and after.
   It covers the four functions as the app and the page call them, the
   paths that are not served (the function's source included), a 70 KB body
   (`413`, `Connection: close`), and a body that never finishes arriving
   (cut off at 15.0 s with a `500`, one line in the journal, the next
   request normal).

2. **The systemd unit**, hardening included. The hardening is right only if
   the service really starts: an option Node cannot live with shows as
   "Failed to start", with the reason in the journal.

   ```sh
   systemd-analyze verify /etc/systemd/system/deepflux-api.service      # exit status 0, nothing about this unit
   systemd-analyze security deepflux-api.service                        # runs, and lists each option
   systemctl start deepflux-api && systemctl status deepflux-api --no-pager   # active (running)
   journalctl -u deepflux-api -n 20 --no-pager                          # listening on http://127.0.0.1:8787
   systemctl show deepflux-api -p MemoryHigh -p MemoryMax
   # MemoryHigh=157286400
   # MemoryMax=209715200
   ```

   On 2026-12-27: started, and `systemd-analyze security` answered `2.6
   OK`. (`systemd-analyze verify` prints one warning that is Ubuntu's own,
   `snapd.service:23: Unknown key name 'RestartMode'`; nothing of this
   unit.) The unit carries `SystemCallFilter=@system-service` with
   `SystemCallErrorNumber=EPERM` — see "Traps met".

3. **SIGTERM on Linux**: a clean stop, exit status 0.

   ```sh
   sudo systemctl stop deepflux-api
   journalctl -u deepflux-api -n 5 --no-pager      # "Deactivated successfully"; never "code=killed"
   sudo systemctl start deepflux-api
   ```

   On 2026-12-27, at the first restart: `deepflux-api.service: Deactivated
   successfully.`

4. **The Redis configuration and the instance's memory ceiling.** Redis
   refuses to start on a directive it does not know, so a running instance is
   the proof that the file is valid for 6.0.16.

   ```sh
   systemctl is-active redis-server@deepflux                 # active
   journalctl -u redis-server@deepflux -n 30 --no-pager      # "Ready to accept connections"; no "Bad directive"
   systemctl show redis-server@deepflux -p MemoryHigh -p MemoryMax -p User
   # MemoryHigh=104857600
   # MemoryMax=134217728
   # User=redis-deepflux
   # then, in the root shell of the lifetime-counter step (the password in $PW):
   REDISCLI_AUTH="$PW" redis-cli -p 6381 CONFIG GET maxmemory            # 67108864
   REDISCLI_AUTH="$PW" redis-cli -p 6381 CONFIG GET maxmemory-policy     # noeviction
   ```

   On 2026-12-27: all of it as written, and `appendonly` yes. The first
   restart left no error line in the instance's journal.

5. **Caddy**: every line marked "MUST pass `caddy validate`" in
   `caddy-block.txt`. The dotfiles rule also covers `/.well-known/`: Caddy
   answers the ACME (certificate) HTTP challenge itself, before the site
   routes, as far as its documentation goes. Confirm it at the first
   certificate issue or renewal.

   On 2026-12-27 the block passed `caddy validate` on the VM, as the
   service's own user, against a COPY of the configuration — as written,
   with the fallback on, and again with the installer rule. It went into
   the live configuration that evening (15:47 UTC). The two certificates
   were issued by Let's Encrypt minutes after the names were switched, so
   the dotfiles rule does not come between Caddy and the ACME challenge.
   Every rule was then read back live — and one was found not to hold: the
   dotfiles rule, which had passed the validation, matched nothing. It is
   `path_regexp` since 15:56 UTC, and the probe answers 404 ("Traps met").

  ```sh
   caddy list-modules | grep -E 'caddy\.http\.(handlers\.(encode|headers|request_body|reverse_proxy|file_server|static_response|subroute)|matchers\.(path|not|expression))$'
   # prints the modules the block uses: encode, header, request_body, reverse_proxy,
   # file_server, respond (static_response), handle (subroute), and the path /
   # not / expression matchers. All of them are part of the standard build; any
   # one missing here is not on this machine.
   sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile   # "Valid configuration"
   sudo systemctl reload caddy
   # then the edge checks under "Verify from outside" (HSTS on /api, 413, no
   # content-encoding on the installer, the two static guards)
   journalctl -u caddy -n 100 --no-pager | grep -iE 'error|warn'           # nothing about deepflux.space
   ```

6. **A body that never finishes, on a path that is no function.** Measured on
   the VM on 2026-12-27: the `404` goes out at once (no function runs, so no
   function timer starts), and the connection then stayed open until the
   runner's idle timeout - 126 s. Node's own `requestTimeout` (30 s) does not
   end a connection that has been answered. Since the same day the `404`
   carries `Connection: close` when the request announced a body, and the
   server closes the connection with it:

   ```sh
   (printf 'POST /api/nope HTTP/1.1\r\nHost: x\r\nContent-Length: 5000\r\n\r\nab'; sleep 3) | nc 127.0.0.1 8787
   # HTTP/1.1 404 Not Found, Connection: close; the server closes the connection with it
   ```

   `vm-deepflux-loopback-check.sh` holds the same probe.

7. **The fallback block** (downloads while the runner restarts). It is on
   since 2026-12-27. These three read its live behaviour back — done at the
   switch that evening (15:53 UTC): `302`, `502`, `502`, the counter
   unchanged, and the runner answering again two seconds after its start:

   ```sh
   sudo systemctl stop deepflux-api
   curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' 'https://deepflux.space/api/download?f=DeepFlux10.0Setup.exe'   # 302 https://deepflux.space/deepflux/DeepFlux10.0Setup.exe
   curl -s -o /dev/null -w '%{http_code}\n' 'https://deepflux.space/api/stats'                                             # 502
   curl -s -o /dev/null -w '%{http_code}\n' 'https://deepflux.space/api/download?f=..%2Fx'                                  # 502: an odd name gets the plain error
   sudo systemctl start deepflux-api
   ```

## Going back to Vercel

The function files never changed, so Vercel serves them again as soon as
DNS points `deepflux.space` at it: remove the two records added at the
switch (the apex A `rec_69c1b1694a753a80e46fa8b1` and the www A
`rec_ab4920dd121b8f2af1a6fda5`) and the platform's own default records for
the apex answer again. `dl.deepflux.space` can stay: it is the project's
own domain. The data does not follow: clicks counted on the VM stay in the
VM's Redis.

**The old Upstash store is gone** (`upstash-kv-cyan-flask`, the Free plan;
deleted 2026-12-28, its variables taken off the Vercel project). The
functions answer "not configured" and count nothing until a Redis store
exists for the project again: create one from Vercel's Marketplace and
connect it to `deep-flux`, which sets the `KV_REST_API_*` pair the functions
accept. A new store is empty, so set `df:dl:total` to the VM's current
number first (on the VM, as root: `redis-cli -p 6381 GET df:dl:total`, with
the instance's password; and subtract the downloads of the checks you run
afterwards), or accept the gap. What the old store held is in
`upstash-counters-2026-12-28.txt`, for the per-file counts.

To retire the VM side: remove the two blocks from Caddy with the tool and
reload, then `sudo systemctl disable --now deepflux-api
redis-server@deepflux`.

## Traps met

- **`caddy validate` accepts a `path` pattern that matches nothing.** The
  dotfiles rule was first written as a regular expression between slashes
  given to `path` (`/\/\.[^\/]*(\/|$)/`). It adapted, it validated, the
  reload went through — and the site answered 200 for a dotfile in its
  root (2026-12-27, read back live with a probe in place; nothing had
  noticed before because the site root holds no dotfile). The same
  expression as `path_regexp` answered 404 in a ten-second experiment with
  a throwaway server on a loopback port, with ordinary files still served.
  A validation proves that a configuration loads; what a rule DOES is read
  back with the thing it is about in place.
- **A resolver that still holds the old answer sends "from outside" checks
  to the old platform.** Right after the switch the public resolvers
  answered this machine's address and the checking machine's own resolver
  still answered Vercel's: one run of the checks "passed" against the old
  deployment. Pin the names (`--resolve`) until the record is old, and read
  the `Server` header back.
- **The checks' own downloads are in the public number.** Every counted
  download of a check is a download. At the switch the counter read 561 =
  553 carried over + 8 of the checks; it was set back to 553 by hand. The
  next day a check of the whole chain (302 → 302 → 206) added one more; it
  was taken out with `DECRBY df:dl:total 1` and the same on the file's own
  key, with the password read from the runner's env file, never printed.
- **The runner's Redis is named `DEEPFLUX_REDIS_URL`**, not `REDIS_URL`. A
  script that looks for the other name finds nothing.
- **Pipelines are not all strings.** The functions send scores, timestamps and
  the 120 s TTL as JSON numbers; the adapter stringifies them.
- **INCR answers a number, GET a string.** Redis and Upstash both do, and
  `stats.js` relies on it (`parseInt` of the total read with GET).
- **`room.js` reads `x-forwarded-for`** (`?mode=myip`), not `heartbeat.js`.
  Caddy sets the header, so a host still learns its public address.
- **A URL is a secret.** Node's invalid-URL error keeps the whole input, so the
  runner never logs that error object: one line without it instead.
- **The clock starts with the request, not after its body.** Armed after the
  body read, the 15 s left a client that trickles or withholds its body to
  Node's own requestTimeout (300 s). Now the timer is armed first; a timeout
  during the body sends the 500 with `Connection: close` (the body is half
  read, so the connection cannot be reused), and the function does not run.
- **Keep-alive.** Caddy keeps idle backend connections for minutes; Node closes
  them after 5 s by default, which causes sporadic errors on reuse. The runner
  raises its idle timeout to 125 s so Caddy always closes first.
- **`MemoryDenyWriteExecute` is off for Node, `SystemCallFilter` is on.** A
  filter ends a process with SIGSYS only when no `SystemCallErrorName` or
  `-Number` is set. With `@system-service` and `SystemCallErrorNumber=EPERM`
  — as the owner's other Node service on that machine, hub-store, runs — the
  runner started and passed its whole contract on the VM (2026-12-27). What
  stayed off is `MemoryDenyWriteExecute`: memory never writable and
  executable at once does not suit Node's JIT.
- **HEAD answers carry no `Content-Length`** (Node drops the body itself).
  Status and headers match the GET answer otherwise.
- **The Redis instance runs as `redis-deepflux`, not `redis`**: a drop-in for
  `redis-server@deepflux.service` sets `User=`, `Group=` and `ExecStart=`
  (step 4). Its data directory must belong to that user. On the VM the stock
  template (Ubuntu 22.04, Redis 6.0.16) sets no `ExecStop` and
  `TimeoutStopSec=0`, so systemd stops the instance with SIGTERM, which
  Redis handles cleanly: the first restart left no error in the journal.
  (Checked on 2026-12-27: an earlier version of this note expected a
  `redis-cli shutdown` without port or password from the stock unit.)
- **`bind 127.0.0.1 ::1`** fails on a machine with IPv6 disabled: drop `::1`.
- **`.vercelignore` does not list `vm/`**: a deploy from `website/` would
  publish this folder as static files. It holds no secrets, but add `vm` to
  `.vercelignore` if a Vercel deploy ever happens again.
