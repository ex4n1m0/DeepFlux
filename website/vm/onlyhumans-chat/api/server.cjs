// OnlyHumans chat hub API — the HTTP front of the restored OnlyHumans chat
// (onlyhumans.deepflux.space). The route handlers are the original Vercel
// Node functions of the OnlyHumans hub (api/*.ts, bundled unchanged into
// ./handlers/); this file gives them a small Vercel-style req/res and routes
// the paths:
//   GET  /api/gk                 the public universe key (OH_GK_B64/VERSION)
//   PUT  /api/reg                signed peer registration
//   GET  /api/lookup/<peerId>    latest signed registration
//   PUT  /api/room               claim hosting of a room (first writer wins)
//   GET  /api/room/<roomId>      current host record
//   PUT  /api/inbox              store sealed envelopes (mailbox)
//   GET  /api/inbox/<peerId>     signed, destructive drain
//   POST /api/presence           anonymous online count
// It listens on loopback only; Caddy terminates TLS and serves /api/* here.
'use strict';

const http = require('node:http');
const path = require('node:path');

const PORT = Number(process.env.PORT || 3212);
const HOST = String(process.env.LISTEN || '127.0.0.1').replace(/:\d+$/, '') || '127.0.0.1';
const MAX_BODY = 1024 * 1024;          // a push holds at most 16 letters
const NAMES = ['gk', 'reg', 'room', 'room_id', 'inbox', 'inbox_peer', 'lookup', 'presence'];
const handlers = {};
for (const name of NAMES) {
  handlers[name] = require(path.join(__dirname, 'handlers', name + '.cjs')).default;
}

function fail(res, status, message) {
  if (res.headersSent) return;
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify({ error: message }));
}

function route(pathname, query) {
  const seg = pathname.split('/').filter(Boolean);
  if (seg[0] !== 'api') return null;
  if (seg.length === 2) {
    const one = { gk: 'gk', reg: 'reg', room: 'room', inbox: 'inbox', presence: 'presence' }[seg[1]];
    return one ? handlers[one] : null;
  }
  if (seg.length === 3) {
    if (seg[1] === 'room' && /^[0-9a-fA-F]{1,64}$/.test(seg[2])) {
      query.roomId = seg[2];
      return handlers.room_id;
    }
    if (seg[1] === 'inbox' && seg[2].length <= 128) {
      query.peerId = decodeURIComponent(seg[2]);
      return handlers.inbox_peer;
    }
    if (seg[1] === 'lookup' && seg[2].length <= 128) {
      query.peerId = decodeURIComponent(seg[2]);
      return handlers.lookup;
    }
  }
  return null;
}

const server = http.createServer((req, res) => {
  if (req.method === 'OPTIONS') { res.writeHead(204); res.end(); return; }
  let parsed;
  try {
    parsed = new URL(req.url, 'http://localhost');
  } catch (e) {
    fail(res, 400, 'bad url');
    return;
  }
  if (parsed.pathname === '/healthz') {
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end('{"ok":true}');
    return;
  }
  const query = {};
  for (const [k, v] of parsed.searchParams.entries()) query[k] = v;
  const handler = route(parsed.pathname, query);
  if (!handler) { fail(res, 404, 'not found'); return; }

  const chunks = [];
  let size = 0;
  let tooBig = false;
  req.on('data', (c) => {
    if (tooBig) return;
    size += c.length;
    if (size > MAX_BODY) { tooBig = true; fail(res, 413, 'body too large'); return; }
    chunks.push(c);
  });
  req.on('error', () => { if (!res.headersSent) fail(res, 400, 'request error'); });
  req.on('end', () => {
    if (tooBig) return;
    const raw = Buffer.concat(chunks);
    let body;
    const ct = String(req.headers['content-type'] || '').split(';')[0].trim().toLowerCase();
    if (raw.length && ct === 'application/json') {
      try { body = JSON.parse(raw.toString('utf8')); }
      catch (e) { fail(res, 400, 'bad json'); return; }
    } else if (raw.length) {
      body = raw.toString('utf8');
    }
    const vreq = { method: req.method, url: req.url, headers: req.headers, query, body, cookies: {} };
    const vres = {
      statusCode: 200,
      setHeader(k, v) { if (!res.headersSent) res.setHeader(k, v); return this; },
      getHeader(k) { return res.getHeader(k); },
      status(code) { this.statusCode = code; return this; },
      json(obj) {
        if (!res.headersSent) {
          res.statusCode = this.statusCode;
          res.setHeader('content-type', 'application/json; charset=utf-8');
        }
        res.end(JSON.stringify(obj));
        return this;
      },
      send(payload) {
        if (!res.headersSent) res.statusCode = this.statusCode;
        res.end(payload);
        return this;
      },
      end(payload) {
        if (!res.headersSent) res.statusCode = this.statusCode;
        res.end(payload);
        return this;
      },
    };
    const onError = (err) => {
      // Never log request data or headers: a query can carry a signature and
      // the store's own errors can name a key. The message only.
      console.error('[oh-hub] handler failed:', err && err.message ? err.message : 'error');
      if (!res.headersSent) fail(res, 500, 'internal error');
      else res.end();
    };
    try {
      const maybe = handler(vreq, vres);
      if (maybe && typeof maybe.then === 'function') maybe.catch(onError);
    } catch (err) {
      onError(err);
    }
  });
});

server.listen(PORT, HOST, () => {
  console.log('[oh-hub] listening on ' + HOST + ':' + PORT);
});
