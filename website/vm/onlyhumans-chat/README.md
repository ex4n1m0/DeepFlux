# OnlyHumans chat hub — restored for the DeepFlux Room (2026-12-29)

The DeepFlux **Room tab** loads `https://onlyhumans.deepflux.space/join#room=deepflux`.
On 2026-12-27 the OnlyHumans site and its Vercel project were removed (owner's
reorganisation), so the Room tab showed a dead page. The owner asked for the
OnlyHumans chat back as **one global room with the word DeepFlux**
(2026-12-29: "lets create a global chat room with the word DeepFlux for that
room"). This folder is the kit that runs it on the VM.

## What runs on the VM

| Piece | What it is |
| --- | --- |
| `oh-deepflux-store.service` | The `hub-store` program (byte-identical to the ones on the VM — `hub-store` and the removed `hub-store-oh`), own token, **Redis 127.0.0.1:6380** (`redis-server@oh2`, user `redis-oh2`), key prefixes `peer:,room:,inbox:,rl:,presence`. |
| `oh-deepflux-api.service` | The **eight original OnlyHumans hub route handlers** (`api/gk`, `api/reg`, `api/lookup/<peer>`, `api/room`, `api/room/<id>`, `api/inbox`, `api/inbox/<peer>`, `api/presence`), bundled unchanged with esbuild into `api/handlers/*.cjs` and served by the small Vercel-style adapter `api/server.cjs` on **127.0.0.1:3212**. Its `HUB_STORE_URL` is the loopback store (http://127.0.0.1:38120 — the handlers accept http on 127.0.0.1 by design). |
| Caddy block `onlyhumans.deepflux.space` | `/api/*` to 127.0.0.1:3212; everything else static from `/opt/sites/onlyhumans` (clean URLs via `try_files {path} {path}.html {path}/`). |
| DNS | `onlyhumans.deepflux.space` A → the VM (Vercel DNS `rec_9a87dd5f934e1df54233ea4a`, added 2026-12-29 — the old record went with the deleted Vercel project). |

The universe key is the public OnlyHumans 1.2.0 GK (`gk_b64 lh96HEK5Zw6Fyb2t8bQTy6Z1tl6Pkh0s5ucJVy7nnSw` —
it ships in the API env file; the GK is public by design). The word room
**DeepFlux** under that key is `ac8807555299fbba49893fdea1625cc1`
(case-insensitive, so the app's default word `deepflux` is the same room).

**Nothing of Deeparzak is touched.** Deeparzak's chat uses its own store
(`hub-store`, 127.0.0.1:38117, Redis 6379, prefixes `dm1:`) and its own
account-scoped rooms on `remote.deepflux.space/api/hub/*`. This is a second,
fully separate instance: different token, different Redis, different key
prefixes, the public OnlyHumans universe.

## Where the files came from

- `api/handlers/*.cjs` — the original OnlyHumans hub handlers
  (`C:\Users\igorc\Documents\OnlyHumans-main\api\*.ts`, the site's last
  deployed source, not version-controlled) bundled with the repo's own
  esbuild 0.28.2 (scratch `oh_hub_build.mjs`).
- `api/server.cjs` — written for this restoration (Vercel-style `req`/`res`
  adapter; never logs request data or headers).
- `store/*` — the `hub-store` program, byte-identical to the two instances
  already on the VM (taken from the removal backup,
  `C:\Users\igorc\Documents\_backups\onlyhumans-solaris-removal-2026-12-27\`
  `vm-onlyhumans-backup.tgz` → `oh-config.tgz` → `opt/hub-store-oh/`).
- The **site assets are not in this repo**: `join.html`, `rooms.html`
  (shipped as `index.html` — the original landing advertises the retired
  OnlyHumans app), `404.html`, `robots.txt`, images and
  `join-assets/portal-LYXAKEWN.js` (the portal bundle, 168,396 bytes) come
  from the same backup and the OnlyHumans-app worktree. The install script
  copies them from the upload directory (`site/`).

## Installing / re-running

```
tar -czf oh-deepflux.tgz install-oh-deepflux.sh api/ site/ store/
gcloud compute scp --zone us-west1-b --project=project-d35bbc10-dd4d-485a-9df \
  oh-deepflux.tgz msp-relay:/tmp/oh-deepflux.tgz
gcloud compute ssh msp-relay --zone us-west1-b --project=project-d35bbc10-dd4d-485a-9df --command '
  rm -rf /tmp/oh-deepflux-src && mkdir -p /tmp/oh-deepflux-src &&
  tar -xzf /tmp/oh-deepflux.tgz -C /tmp/oh-deepflux-src &&
  cd /tmp/oh-deepflux-src && sudo bash -s -- igorc < install-oh-deepflux.sh'
```

The script is additive (nothing of the other services changes) and
idempotent (the store token and the Redis password are kept on re-runs).
Secrets never print and never stand on a command line:
`/etc/oh-deepflux-store.env` (store token, Redis URL) and
`/etc/oh-deepflux-api.env` (GK, store URL, same store token), both
`root:oh-deepflux 640`. Remove with `sudo systemctl disable --now
oh-deepflux-api oh-deepflux-store redis-server@oh2`, delete the Caddy block
and the DNS record.

## Verified 2026-12-29

- The eight routes answer through Caddy (`/api/gk` 200 with the key;
  presence, reg, room, inbox reachable).
- **End-to-end chat**: two members using the DeepFlux repo's own protocol
  implementation (`ircmgr/oh_room.py`, mailbox-only) joined the word
  `DeepFlux`, the first hosted, the second was seated, and messages
  travelled both ways through the hub (scratch `oh_e2e_test.py`, DNS pinned
  — the machine's resolver still held the old parking address for a while).
- The live `/join#room=deepflux` page boots in headless Chrome with the word
  prefilled and no console errors.
- GATE PATCH (owner 2026-12-29, "something strange with the logo" → "remove
  the image, remove the title and remove the slogan below the logo"): the
  join gate's logo `<img class="gate-logo">`, the `gate-top` title line and
  the `<h2>` slogan are removed from the template in `portal/app.ts` of
  OnlyHumans-main (three lines) and the bundle was rebuilt with the site's
  own command (`esbuild portal/app.ts --bundle --minify --format=iife
  --outdir=join-assets --entry-names=portal-[hash]` + `node
  portal/link-bundle.mjs`), then deployed to both `/opt/sites/onlyhumans`
  and `/opt/oh-deepflux/site`. A real browser join through the rebuilt
  bundle works (gate → chat composer, no failing requests).
- GATE RANDOM WORD (owner 2026-12-29: "add a button to create a room word for
  people that don't want to think... this word should be like a password with
  12 characters... the user have the hability to copy that word before
  pressing the button to enter the room... all 3 box are the same size"): the
  gate is now stacked — name on top, the word field below it (with a Copy
  button inside its right edge), the Enter button below that, and "Create
  random room name" under it; all four share one width. The generator makes a
  crypto-random 12-character word (upper + lower + digit + symbol, no
  ambiguous characters) into the word field; Copy puts the current word on
  the clipboard. Implemented in portal/app.ts (template + handlers +
  `randomWord()` + four i18n keys) and join.html (gate CSS); bundle rebuilt
  with the site's own command. Verified live: equal widths, 12-char mixed
  word, clipboard round-trip, and a full join.
- TECHNICAL DETAILS PAGE (owner 2026-12-29: "i miss the technical
  information, add one button to this page that will open another page with
  all the technical details"): the landing now has a "Technical details"
  button below Join → `/details` (details.html) — the how-it-works steps,
  the security-in-plain-terms cards, the encryption/key-stack/rotation
  write-up, the hub table (TTLs), the API, the mail budgets, and the FAQ,
  in the same minimal dark-teal style (content recovered from the original
  site's index.html in the git mirror, plus the hub facts from this kit).
  Deployed to both site copies; the Caddy block already serves
  extensionless clean URLs.
- LIVE-ROOMS BUTTON (owner 2026-12-29, "add a button inside the technical
  details that will show how many rooms are online... just want to make sure
  this is not a constant reporting thing"): the details page's hub section
  has a "Check how many rooms are online" button — one press makes exactly
  ONE GET /api/presence (a bounded scan of the live room records + presence
  tokens, the route already answered `{online, rooms}`), the numbers render
  beside it, and nothing polls. Verified in headless Chrome: 1 presence call
  per press, 0 further calls after 6.5 s of waiting.
- LANDING SIMPLIFIED (owner 2026-12-29, "now make this website also much more
  simple without the image"): `index.html` is now a minimal page — the
  wordmark as text, one tagline, one Join button, no images (the old
  rooms.html/hero copy stays on /rooms). Deployed to both site copies;
  rendered in headless Chrome with 0 images, no failed requests.
- The full 38-check site verification passes (the Vercel edge unfroze the
  same day after the owner paid the overdue invoice).
