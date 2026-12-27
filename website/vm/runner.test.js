'use strict';
// runner.test.js — run with: node --test runner.test.js
//
// Nothing here touches the network. Redis is an in-process fake that speaks
// real RESP2 over a loopback socket, and the "Upstash" the functions call is
// answered inside the runner before any socket is opened. The integration
// tests load the real function files from ../api, unmodified.

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const crypto = require('node:crypto');
const { spawn } = require('node:child_process');
const { once } = require('node:events');

const runner = require('./runner.js');

// A real token or URL set on this machine must not leak into the tests.
const OWNED_ENV = /^(UPSTASH_|KV_REST_API_|DEEPFLUX_|PORT$)/;
for (const key of Object.keys(process.env)) {
  if (OWNED_ENV.test(key)) delete process.env[key];
}

const realFetch = globalThis.fetch;
const LIMIT = 64 * 1024;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// ---------------------------------------------------------------- helpers

// Sets environment variables for one test and puts the old values back.
function useEnv(t, vars) {
  const saved = {};
  for (const [key, value] of Object.entries(vars)) {
    saved[key] = process.env[key];
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  t.after(() => {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
}

// process.env minus everything the runner reads, plus the given overrides.
function cleanEnv(overrides) {
  const env = {};
  for (const [key, value] of Object.entries(process.env)) {
    if (!OWNED_ENV.test(key)) env[key] = value;
  }
  return { ...env, ...overrides };
}

// One request to the runner over a connection of its own (agent: false), so
// no client socket outlives the test that made it.
function call(port, { method = 'GET', path: requestPath = '/', headers = {}, body } = {}) {
  // Node's client does not frame a body for OPTIONS or DELETE by itself, so
  // the length is always spelled out.
  const sentHeaders = body !== undefined && !Object.keys(headers).some((key) => key.toLowerCase() === 'content-length')
    ? { ...headers, 'Content-Length': String(Buffer.byteLength(body)) }
    : headers;
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, method, path: requestPath, headers: sentHeaders, agent: false }, (res) => {
      const chunks = [];
      res.on('data', (chunk) => chunks.push(chunk));
      res.on('end', () => {
        const received = Buffer.concat(chunks);
        resolve({ status: res.statusCode, headers: res.headers, buffer: received, text: received.toString('utf8') });
      });
      res.on('aborted', () => reject(new Error('response aborted')));
    });
    req.on('error', reject);
    req.end(body);
  });
}

// A POST without Content-Length: Node sends it with chunked encoding, so the
// server has to count the bytes as they arrive.
function callChunked(port, requestPath, chunks) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, method: 'POST', path: requestPath, headers: {}, agent: false }, (res) => {
      const parts = [];
      res.on('data', (chunk) => parts.push(chunk));
      res.on('end', () => resolve({ status: res.statusCode, text: Buffer.concat(parts).toString('utf8') }));
      res.on('aborted', () => reject(new Error('response aborted')));
    });
    req.on('error', reject);
    for (const chunk of chunks) req.write(chunk);
    req.end();
  });
}

// A POST sent in pieces, with `pauseMs` between them: the headers are on the
// wire for a while before the body is complete. `agent` lets a test reuse the
// connection afterwards.
function callInPieces(port, requestPath, chunks, pauseMs, agent = false) {
  const contentLength = chunks.reduce((size, chunk) => size + Buffer.byteLength(chunk), 0);
  return new Promise((resolve, reject) => {
    const req = http.request({
      host: '127.0.0.1', port, method: 'POST', path: requestPath, agent, headers: { 'Content-Length': String(contentLength) },
    }, (res) => {
      const localPort = res.socket.localPort;   // the socket is detached again by the time 'end' fires
      const parts = [];
      res.on('data', (chunk) => parts.push(chunk));
      res.on('end', () => resolve({
        status: res.statusCode, headers: res.headers, text: Buffer.concat(parts).toString('utf8'), localPort,
      }));
      res.on('aborted', () => reject(new Error('response aborted')));
    });
    req.on('error', reject);
    (async () => {
      for (const chunk of chunks) {
        if (req.destroyed) return;
        req.write(chunk);
        await sleep(pauseMs);
      }
      req.end();
    })().catch(reject);
  });
}

// A raw socket that sends `requestBytes` and then sends nothing more. It
// resolves with everything the server wrote before the connection closed,
// and with who closed it: the server, or this client once `giveUpMs` passed.
function sendAndStall(port, requestBytes, giveUpMs) {
  return new Promise((resolve) => {
    const socket = net.connect(port, '127.0.0.1', () => socket.write(requestBytes));
    let received = '';
    let gaveUp = false;
    socket.on('data', (chunk) => { received += chunk.toString('utf8'); });
    socket.on('error', () => {});             // the server may cut this connection, or reset it
    socket.on('close', () => resolve({ received, closedByServer: !gaveUp }));
    socket.setTimeout(giveUpMs, () => {
      gaveUp = true;
      socket.destroy();
    });
  });
}

function postJson(port, requestPath, payload, headers = {}) {
  const body = typeof payload === 'string' ? payload : JSON.stringify(payload);
  return call(port, { method: 'POST', path: requestPath, headers: { 'Content-Type': 'application/json', ...headers }, body });
}

// A raw socket that sends the given bytes and then goes away.
function connectAndAbort(port, requestBytes, afterMs = 5) {
  return new Promise((resolve) => {
    const socket = net.connect(port, '127.0.0.1', () => {
      socket.write(requestBytes);
      setTimeout(() => { socket.destroy(); resolve(); }, afterMs);
    });
    socket.on('error', () => {});
  });
}

// Stands in for a function file. `?behaviour=` picks what it does, so one app
// covers every case; the default echoes the method, req.query and req.body.
async function behaviour(req, res) {
  switch (req.query.behaviour) {
    case 'send-text': return res.status(400).send('bad file');
    case 'send-buffer': return res.status(200).send(Buffer.from([0, 1, 2, 255]));
    case 'send-object': return res.send({ a: 1 });
    case 'json': return res.status(201).json({ ok: true, n: 1.5 });
    case 'json-custom':
      res.setHeader('Content-Type', 'application/problem+json');
      return res.json({ ok: false });
    case 'end': return res.status(204).end();
    case 'redirect': return res.redirect(302, '/deepflux/DeepFlux10.0Setup.exe');
    case 'redirect-default': return res.redirect('/elsewhere');
    case 'native':
      assert.equal(res.status(418), res, 'res.status() must return res');
      res.setHeader('X-Native', 'yes');
      return res.end('native');
    case 'throw-sync': throw new Error('secret-ish detail');
    case 'throw-async': throw new Error(`async ${req.body}`);
    case 'hang': return new Promise(() => {});
    case 'hang-after-headers':
      res.writeHead(200);
      res.write('partial');
      return new Promise(() => {});
    case 'return-silent': return undefined;
    case 'answer-late':
      await sleep(300);
      return res.json({ late: true });
    default:
      res.setHeader('X-Seen-Method', req.method);
      return res.json({ method: req.method, query: req.query, body: req.body });
  }
}

const fourTimes = (fn) => ({ download: fn, heartbeat: fn, room: fn, stats: fn });

// runner.start() for a configuration that must be refused: resolves with the
// error, and stops the app first if it did start after all, so that a failing
// test leaves no server behind.
async function startRefusing(options) {
  const outcome = await runner.start(options).then((app) => app, (err) => err);
  if (!(outcome instanceof Error)) await outcome.stop();
  return outcome;
}

// ---------------------------------------------------------------- fake Redis
//
// One Map of key → entry and the eight commands the functions use, answering
// real RESP2. Extra commands let the tests look inside and provoke trouble:
//   KEYS <pattern>              what is stored
//   DEBUG DROP                  close the connection without answering
//   DEBUG DROP-AFTER <cmd...>   run the command, then close without answering:
//                               the dangerous case, one that executed but
//                               whose reply is lost
//   DEBUG REPLY <text>          answer with <text> as raw RESP bytes

const CRLF = '\r\n';
const WRONGTYPE = 'WRONGTYPE Operation against a key holding the wrong kind of value';
const simple = (text) => Buffer.from(`+${text}${CRLF}`);
const integer = (value) => Buffer.from(`:${value}${CRLF}`);
const failure = (text) => Buffer.from(`-${text}${CRLF}`);
const bulk = (text) => Buffer.from(text === null ? `$-1${CRLF}` : `$${Buffer.byteLength(text)}${CRLF}${text}${CRLF}`, 'utf8');

// Reads one command (an array of bulk strings) from the start of `buf`:
// { args, consumed }, or null while it is incomplete. Throws on malformed
// input, which is where a client that counts characters instead of bytes
// ends up.
function readCommand(buf) {
  const headerEnd = buf.indexOf(CRLF);
  if (headerEnd === -1) return null;
  const countText = buf.toString('latin1', 1, headerEnd);
  if (buf[0] !== 0x2a || !/^\d+$/.test(countText) || countText === '0') throw new Error('bad command header');
  let position = headerEnd + 2;
  const args = [];
  for (let i = 0; i < Number(countText); i += 1) {
    const lengthEnd = buf.indexOf(CRLF, position);
    if (lengthEnd === -1) return null;
    const lengthText = buf.toString('latin1', position + 1, lengthEnd);
    if (buf[position] !== 0x24 || !/^\d+$/.test(lengthText)) throw new Error('bad bulk-string header');
    const end = lengthEnd + 2 + Number(lengthText);
    if (buf.length < end + 2) return null;
    if (buf[end] !== 0x0d || buf[end + 1] !== 0x0a) throw new Error('bulk string not followed by CRLF: length was not a byte count');
    args.push(buf.toString('utf8', lengthEnd + 2, end));
    position = end + 2;
  }
  return { args, consumed: position };
}

async function startFakeRedis({ password = '', port = 0 } = {}) {
  const store = new Map();      // key → { kind: 'string' | 'zset', value | members, expireAt }
  const received = [];          // every command seen, as arrays of strings
  const sockets = new Set();

  const live = (key) => {
    const entry = store.get(key);
    if (entry && entry.expireAt !== null && entry.expireAt <= Date.now()) {
      store.delete(key);
      return undefined;
    }
    return entry;
  };
  const string = (key) => {
    const entry = live(key);
    if (entry && entry.kind !== 'string') throw new Error(WRONGTYPE);
    return entry;
  };
  // The sorted set at `key`. Only a command that writes may create it: ZCARD
  // on a missing key must not leave an empty set behind.
  const zset = (key, create = false) => {
    let entry = live(key);
    if (!entry) {
      if (!create) return new Map();
      entry = { kind: 'zset', members: new Map(), expireAt: null };
      store.set(key, entry);
    } else if (entry.kind !== 'zset') {
      throw new Error(WRONGTYPE);
    }
    return entry.members;
  };

  function execute(socket, args) {
    const [name, ...rest] = args;
    const command = name.toUpperCase();
    if (command !== 'AUTH' && !socket.authed) return failure('NOAUTH Authentication required.');
    try {
      switch (command) {
        case 'AUTH': {
          const given = rest.length === 2 ? rest[1] : rest[0];
          socket.authed = given === password;
          return socket.authed ? simple('OK') : failure('WRONGPASS invalid username-password pair or user is disabled.');
        }
        case 'SELECT':
          return /^\d+$/.test(rest[0]) && Number(rest[0]) < 16 ? simple('OK') : failure('ERR DB index is out of range');
        case 'PING': return simple('PONG');
        case 'GET': {
          const entry = string(rest[0]);
          return bulk(entry ? entry.value : null);
        }
        case 'SET': {
          const [key, value, ...options] = rest;
          let expireAt = null;
          let notIfPresent = false;
          for (let i = 0; i < options.length; i += 1) {
            if (options[i] === 'EX') {
              expireAt = Date.now() + Number(options[i + 1]) * 1000;
              i += 1;
            } else if (options[i] === 'NX') {
              notIfPresent = true;
            } else {
              return failure('ERR syntax error');
            }
          }
          if (notIfPresent && live(key)) return bulk(null);
          store.set(key, { kind: 'string', value, expireAt });
          return simple('OK');
        }
        case 'INCR': {
          const entry = string(rest[0]) || { kind: 'string', value: '0', expireAt: null };
          if (!/^-?\d+$/.test(entry.value)) return failure('ERR value is not an integer or out of range');
          entry.value = String(BigInt(entry.value) + 1n);
          store.set(rest[0], entry);
          return integer(entry.value);
        }
        case 'ZADD': {
          const members = zset(rest[0], true);
          const isNew = !members.has(rest[2]);
          members.set(rest[2], Number(rest[1]));
          return integer(isNew ? 1 : 0);
        }
        case 'ZREM': {
          const members = zset(rest[0]);
          let removed = 0;
          for (const member of rest.slice(1)) {
            if (members.delete(member)) removed += 1;
          }
          return integer(removed);
        }
        case 'ZREMRANGEBYSCORE': {
          const members = zset(rest[0]);
          const bound = (text) => (text === '-inf' ? -Infinity : text === '+inf' ? Infinity : Number(text));
          const [min, max] = [bound(rest[1]), bound(rest[2])];
          let removed = 0;
          for (const [member, score] of members) {
            if (score >= min && score <= max) {
              members.delete(member);
              removed += 1;
            }
          }
          return integer(removed);
        }
        case 'ZCARD': return integer(zset(rest[0]).size);
        case 'DEL': {
          let removed = 0;
          for (const key of rest) {
            if (live(key)) {
              store.delete(key);
              removed += 1;
            }
          }
          return integer(removed);
        }
        case 'KEYS': {
          const [pattern] = rest;
          const keys = [...store.keys()].filter((key) => live(key))
            .filter((key) => (pattern.endsWith('*') ? key.startsWith(pattern.slice(0, -1)) : key === pattern));
          return Buffer.from(`*${keys.length}${CRLF}${keys.map((key) => `$${Buffer.byteLength(key)}${CRLF}${key}${CRLF}`).join('')}`);
        }
        case 'DEBUG': {
          if (rest[0] === 'DROP') {
            socket.destroy();
            return null;
          }
          if (rest[0] === 'DROP-AFTER') {
            execute(socket, rest.slice(1));
            socket.destroy();
            return null;
          }
          if (rest[0] === 'REPLY') return Buffer.from(rest[1], 'utf8');
          return failure(`ERR DEBUG ${rest[0]} is not a known subcommand`);
        }
        default:
          return failure(`ERR unknown command '${name}'`);
      }
    } catch (err) {
      return failure(err.message);
    }
  }

  const server = net.createServer((socket) => {
    sockets.add(socket);
    socket.authed = !password;
    socket.on('error', () => {});           // clients drop connections on purpose here
    socket.on('close', () => sockets.delete(socket));
    let pending = Buffer.alloc(0);
    socket.on('data', (chunk) => {
      pending = Buffer.concat([pending, chunk]);
      for (;;) {
        let command;
        try {
          command = readCommand(pending);
        } catch (err) {
          socket.destroy(err);
          return;
        }
        if (!command) return;
        pending = pending.subarray(command.consumed);
        received.push(command.args);
        const reply = execute(socket, command.args);
        if (reply) socket.write(reply);
      }
    });
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => {
      server.removeListener('error', reject);
      resolve();
    });
  });
  const actualPort = server.address().port;

  return {
    port: actualPort,
    url: `redis://:${password}@127.0.0.1:${actualPort}/0`,
    store,
    received,
    close() {
      for (const socket of sockets) socket.destroy();
      return new Promise((resolve) => server.close(resolve));
    },
  };
}

// ---------------------------------------------------- routing, req and res

test('routing and the Vercel-style req/res', { timeout: 120000 }, async (t) => {
  const logs = [];
  const fetchBefore = globalThis.fetch;
  const app = await runner.start({
    port: 0,
    functions: fourTimes(behaviour),
    functionTimeoutMs: 400,
    log: (line) => logs.push(line),
  });
  t.after(() => app.stop());

  await t.test('routes each of the four names to its function', async () => {
    for (const name of ['download', 'heartbeat', 'room', 'stats']) {
      const res = await call(app.port, { path: `/api/${name}?file=${name}` });
      assert.equal(res.status, 200, name);
      assert.deepEqual(JSON.parse(res.text), { method: 'GET', query: { file: name }, body: '' });
    }
  });

  await t.test('anything else under /api/ is 404 "not found", never a file', async () => {
    const paths = [
      '/api/nope', '/api/', '/api/download.js', '/api/download/', '/api/Download', '/api/%64ownload',
      '/api/../api/download.js', '/api/constructor', '/api/__proto__', '/api/hasOwnProperty', '/api/toString',
    ];
    for (const requestPath of paths) {
      const res = await call(app.port, { path: requestPath });
      assert.equal(res.status, 404, requestPath);
      assert.equal(res.text, 'not found', requestPath);
    }
    // With a body too: the 404 is sent without reading it.
    const posted = await call(app.port, { method: 'POST', path: '/api/download.js', body: 'x' });
    assert.equal(posted.status, 404);
    assert.equal((await call(app.port, { path: '/api/stats' })).status, 200);
  });

  await t.test('a path outside /api/ is 404', async () => {
    for (const requestPath of ['/', '/api', '/download', '/index.html', '/deepflux/index.html']) {
      const res = await call(app.port, { path: requestPath });
      assert.equal(res.status, 404, requestPath);
      assert.equal(res.text, 'not found', requestPath);
    }
  });

  await t.test('HEAD is answered by the GET handler, without a body', async () => {
    const requestPath = '/api/stats?x=1';
    const get = await call(app.port, { path: requestPath });
    const head = await call(app.port, { method: 'HEAD', path: requestPath });
    assert.equal(head.status, get.status);
    assert.equal(head.headers['x-seen-method'], 'GET');
    assert.equal(head.headers['content-type'], get.headers['content-type']);
    assert.equal(head.text, '');               // Node drops the body of a HEAD answer itself
  });

  await t.test('other methods reach the function unchanged', async () => {
    for (const method of ['OPTIONS', 'PUT', 'DELETE', 'PATCH']) {
      const res = await call(app.port, { method, path: '/api/room', body: 'x' });
      assert.equal(JSON.parse(res.text).method, method);
    }
  });

  await t.test('req.query: strings from the query string, the last value wins', async () => {
    const res = await call(app.port, {
      path: '/api/download?f=DeepFlux10.0Setup.exe&f=second&empty=&flag&room=a.b:c-d_e&x=%20y%2Bz',
    });
    assert.deepEqual(JSON.parse(res.text).query, {
      f: 'second', empty: '', flag: '', room: 'a.b:c-d_e', x: ' y+z',
    });
    const none = await call(app.port, { path: '/api/download' });
    assert.deepEqual(JSON.parse(none.text).query, {});
  });

  await t.test('req.query cannot pollute prototypes', async () => {
    const res = await call(app.port, { path: '/api/stats?__proto__=polluted&constructor=x' });
    assert.equal(res.status, 200);
    assert.equal(JSON.parse(res.text).query.__proto__, 'polluted');
    assert.equal({}.polluted, undefined);
  });

  await t.test('req.body is the raw text, whatever its Content-Type', async () => {
    const text = '{"id":"inst-1","v":"1.2.3","os":"win32"}';
    for (const contentType of ['application/json', 'text/plain', 'none-given']) {
      const headers = contentType === 'none-given' ? {} : { 'Content-Type': contentType };
      const res = await call(app.port, { method: 'POST', path: '/api/heartbeat', headers, body: text });
      assert.equal(JSON.parse(res.text).body, text, contentType);
    }
    const empty = await call(app.port, { method: 'POST', path: '/api/heartbeat' });
    assert.equal(JSON.parse(empty.text).body, '');
    const unicode = 'héllo ☃ 中文 "quoted" \\ backslash';
    const res = await call(app.port, { method: 'POST', path: '/api/heartbeat', body: unicode });
    assert.equal(JSON.parse(res.text).body, unicode);
    const notJson = await call(app.port, { method: 'POST', path: '/api/heartbeat', body: '{nope' });
    assert.equal(JSON.parse(notJson.text).body, '{nope');
  });

  await t.test('the body is read up to 64 KiB; beyond it: 413 payload too large', async () => {
    logs.length = 0;
    const exact = await call(app.port, { method: 'POST', path: '/api/stats', body: 'a'.repeat(LIMIT) });
    assert.equal(exact.status, 200);
    assert.equal(JSON.parse(exact.text).body.length, LIMIT);

    const multiByteFits = 'a'.repeat(LIMIT - 2) + 'é';
    const fits = await call(app.port, { method: 'POST', path: '/api/stats', body: multiByteFits });
    assert.equal(fits.status, 200);
    assert.equal(JSON.parse(fits.text).body, multiByteFits);

    for (const tooMuch of ['a'.repeat(LIMIT + 1), 'a'.repeat(LIMIT - 1) + 'é', 'a'.repeat(LIMIT * 3)]) {
      const res = await call(app.port, { method: 'POST', path: '/api/stats', body: tooMuch });
      assert.equal(res.status, 413);
      assert.equal(res.text, 'payload too large');
    }
    // Without Content-Length the bytes are counted as they arrive.
    const chunked = await callChunked(app.port, '/api/stats', ['a'.repeat(32 * 1024), 'b'.repeat(32 * 1024), 'c'.repeat(1024)]);
    assert.equal(chunked.status, 413);
    assert.equal(chunked.text, 'payload too large');

    assert.equal((await call(app.port, { path: '/api/stats' })).status, 200, 'the server is fine afterwards');
    assert.deepEqual(logs, [], 'a rejected upload is not a function failure');
  });

  await t.test('res.status/send/json/end/redirect', async () => {
    const at = (name, what) => `/api/${name}?behaviour=${what}`;
    const text = await call(app.port, { path: at('download', 'send-text') });
    assert.equal(text.status, 400);
    assert.equal(text.text, 'bad file');
    assert.match(text.headers['content-type'], /^text\/html; charset=utf-8/);

    const buffer = await call(app.port, { path: at('download', 'send-buffer') });
    assert.equal(buffer.status, 200);
    assert.deepEqual([...buffer.buffer], [0, 1, 2, 255]);
    assert.equal(buffer.headers['content-type'], 'application/octet-stream');

    const object = await call(app.port, { path: at('download', 'send-object') });
    assert.equal(object.text, '{"a":1}');
    assert.match(object.headers['content-type'], /^application\/json/);

    const json = await call(app.port, { path: at('heartbeat', 'json') });
    assert.equal(json.status, 201);
    assert.equal(json.text, '{"ok":true,"n":1.5}');
    assert.match(json.headers['content-type'], /^application\/json; charset=utf-8/);

    const custom = await call(app.port, { path: at('heartbeat', 'json-custom') });
    assert.equal(custom.headers['content-type'], 'application/problem+json', 'a Content-Type already set is kept');

    const end = await call(app.port, { path: at('room', 'end') });
    assert.equal(end.status, 204);
    assert.equal(end.text, '');

    const redirect = await call(app.port, { path: at('stats', 'redirect') });
    assert.equal(redirect.status, 302);
    assert.equal(redirect.headers.location, '/deepflux/DeepFlux10.0Setup.exe');
    assert.equal(redirect.text, '');

    const redirectDefault = await call(app.port, { path: at('stats', 'redirect-default') });
    assert.equal(redirectDefault.status, 302);
    assert.equal(redirectDefault.headers.location, '/elsewhere');

    const native = await call(app.port, { path: at('stats', 'native') });
    assert.equal(native.status, 418, 'res.status() chained, native statusCode and end() work');
    assert.equal(native.headers['x-native'], 'yes');
    assert.equal(native.text, 'native');
  });

  await t.test('a function that throws answers 500 and logs exactly one line', async () => {
    logs.length = 0;
    for (const which of ['throw-sync', 'throw-async']) {
      const res = await call(app.port, { method: 'POST', path: `/api/heartbeat?behaviour=${which}`, body: 'PRIVATE-BODY' });
      assert.equal(res.status, 500, which);
      assert.equal(res.text, '{"error":"internal"}');
      assert.match(res.headers['content-type'], /^application\/json/);
    }
    assert.deepEqual(logs, ['POST /api/heartbeat 500 (error)', 'POST /api/heartbeat 500 (error)']);
    assert.equal((await call(app.port, { path: '/api/stats' })).status, 200);
  });

  await t.test('a function that never answers is answered 500 at the timeout', async () => {
    logs.length = 0;
    const started = Date.now();
    const res = await call(app.port, { path: '/api/room?behaviour=hang' });
    const elapsed = Date.now() - started;
    assert.equal(res.status, 500);
    assert.equal(res.text, '{"error":"internal"}');
    assert.ok(elapsed >= 300 && elapsed < 5000, `took ${elapsed} ms`);
    assert.deepEqual(logs, ['GET /api/room 500 (timeout)']);
    assert.equal((await call(app.port, { path: '/api/stats' })).status, 200);
  });

  await t.test('a function that returns without answering still gets the 500', async () => {
    logs.length = 0;
    const res = await call(app.port, { path: '/api/room?behaviour=return-silent' });
    assert.equal(res.status, 500);
    assert.deepEqual(logs, ['GET /api/room 500 (timeout)']);
  });

  await t.test('the clock starts before the body: a body still arriving at the timeout gets the 500, and the function never runs', async (t) => {
    const calls = [];
    const slow = await runner.start({
      port: 0, functionTimeoutMs: 250, log: (line) => logs.push(line),
      functions: fourTimes((req, res) => { calls.push(req.url); return behaviour(req, res); }),
    });
    t.after(() => slow.stop());
    logs.length = 0;
    // 64 bytes announced, 13 sent, the rest withheld. Nothing but the function
    // timeout can end this: Node's own requestTimeout allows minutes.
    const request = 'POST /api/heartbeat HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 64\r\n\r\n{"id":"slow"';
    const started = Date.now();
    const { received, closedByServer } = await sendAndStall(slow.port, request, 20000);
    const elapsed = Date.now() - started;
    assert.match(received, /^HTTP\/1\.1 500 /, received);
    assert.match(received, /\r\nConnection: close\r\n/i, 'a half-read body leaves the connection unusable');
    assert.ok(received.endsWith('{"error":"internal"}'), received);
    assert.equal(closedByServer, true, 'the connection is closed with the answer, not held open');
    assert.ok(elapsed >= 200 && elapsed < 5000, `answered after ${elapsed} ms`);
    assert.deepEqual(calls, [], 'the function did not run: nothing of this request reached Redis');
    assert.deepEqual(logs, ['POST /api/heartbeat 500 (timeout)']);
    // The same server answers an ordinary request as before.
    const normal = await postJson(slow.port, '/api/heartbeat', '{"id":"fast"}');
    assert.equal(normal.status, 200);
    assert.deepEqual(JSON.parse(normal.text), { method: 'POST', query: {}, body: '{"id":"fast"}' });
    assert.deepEqual(calls, ['/api/heartbeat']);
  });

  await t.test('a body that arrives in pieces is read whole, on a connection that stays open', async (t) => {
    const agent = new http.Agent({ keepAlive: true });
    t.after(() => agent.destroy());
    const first = await callInPieces(app.port, '/api/heartbeat', ['{"id":"piece-', 'one"}'], 50, agent);
    assert.equal(first.status, 200);
    assert.deepEqual(JSON.parse(first.text), { method: 'POST', query: {}, body: '{"id":"piece-one"}' });
    assert.equal(first.headers.connection, 'keep-alive');
    // After a body that came in pieces, the client's agent hands the socket
    // back to its pool a moment after the response ends. A connection the
    // server closed never gets there at all.
    const deadline = Date.now() + 2000;
    while (!Object.values(agent.freeSockets).some((sockets) => sockets.length > 0)) {
      assert.ok(Date.now() < deadline, 'the agent never got the socket back: the connection was closed');
      await sleep(10);
    }
    const second = await callInPieces(app.port, '/api/heartbeat', ['{"id":"two"}'], 0, agent);
    assert.equal(second.status, 200);
    assert.equal(second.localPort, first.localPort, 'the second request reused the first connection');
  });

  await t.test("Node's own request timeout is set to 30 s, not its 300 s default", () => {
    // The net under the function timeout, for headers that stall before there
    // is anything to answer. It does not end a connection the runner has
    // answered: on the VM (2026-12-27) a 404 answered at once left its
    // connection open until the idle timeout, 126 s. The next test is what
    // closes it sooner.
    assert.equal(app.server.requestTimeout, 30000);
  });

  await t.test('a body that never finishes, on a path that is no function: answered at once, and the connection ends with the answer', async (t) => {
    const quick = await runner.start({ port: 0, functionTimeoutMs: 15000, log: (line) => logs.push(line), functions: fourTimes(behaviour) });
    t.after(() => quick.stop());
    logs.length = 0;
    // 5000 bytes announced, 2 sent, the rest withheld. No function runs here,
    // so the function timeout never starts: only the answer's own "this
    // connection ends here" keeps the socket from sitting until the idle
    // timeout (125 s, measured 126 s on the VM before this).
    const request = 'POST /api/nope HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 5000\r\n\r\nab';
    const started = Date.now();
    const { received, closedByServer } = await sendAndStall(quick.port, request, 20000);
    const elapsed = Date.now() - started;
    assert.match(received, /^HTTP\/1\.1 404 /, received);
    assert.ok(received.endsWith('not found'), received);
    assert.match(received, /\r\nConnection: close\r\n/i, 'the answer says the connection ends with it');
    assert.equal(closedByServer, true, 'the server closed the connection, not the idle timeout');
    assert.ok(elapsed < 5000, `closed after ${elapsed} ms, which is the idle timeout, not the answer`);
    assert.deepEqual(logs, [], 'nothing of this is worth a log line');
    // The same answer without a body keeps the connection, as any answer does
    // (on a connection the client means to keep: `call()` closes its own).
    const agent = new http.Agent({ keepAlive: true });
    t.after(() => agent.destroy());
    const plain = await new Promise((resolve, reject) => {
      const req = http.request({ host: '127.0.0.1', port: quick.port, path: '/api/nope', agent }, (res) => {
        res.resume();
        res.on('end', () => resolve({ status: res.statusCode, connection: res.headers.connection }));
      });
      req.on('error', reject);
      req.end();
    });
    assert.equal(plain.status, 404);
    assert.equal(plain.connection, 'keep-alive');
    assert.equal((await call(quick.port, { path: '/api/stats' })).status, 200);
  });

  await t.test('a function that stalls after its headers are sent loses the socket', async () => {
    logs.length = 0;
    const outcome = await call(app.port, { path: '/api/stats?behaviour=hang-after-headers' })
      .then(() => 'complete', (err) => err.code || err.message);
    assert.notEqual(outcome, 'complete');
    assert.deepEqual(logs, ['GET /api/stats 200 (timeout)']);
    assert.equal((await call(app.port, { path: '/api/stats' })).status, 200);
  });

  await t.test('the timeout comes from DEEPFLUX_FUNCTION_TIMEOUT_MS', async (t) => {
    useEnv(t, { DEEPFLUX_FUNCTION_TIMEOUT_MS: '150' });
    const mine = await runner.start({ port: 0, functions: fourTimes(behaviour), log: () => {} });
    t.after(() => mine.stop());
    const started = Date.now();
    assert.equal((await call(mine.port, { path: '/api/stats?behaviour=hang' })).status, 500);
    assert.ok(Date.now() - started < 2000);
  });

  await t.test('clients that leave mid-body leave the server healthy and unlogged', async () => {
    logs.length = 0;
    const partial = 'POST /api/stats HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1000\r\n\r\n{"partial":';
    const tooLarge = `POST /api/stats HTTP/1.1\r\nHost: localhost\r\nContent-Length: ${LIMIT + 1}\r\n\r\nabc`;
    for (let i = 0; i < 3; i += 1) {
      await connectAndAbort(app.port, partial);
      await connectAndAbort(app.port, tooLarge);
    }
    await sleep(150);
    assert.equal((await call(app.port, { path: '/api/stats' })).status, 200);
    assert.deepEqual(logs, []);
  });

  await t.test('the logs never carry a body, a token or an error message', async () => {
    logs.length = 0;
    await call(app.port, {
      method: 'POST',
      path: '/api/heartbeat?behaviour=throw-async',
      headers: { Authorization: 'Bearer PRIVATE-TOKEN' },
      body: 'PRIVATE-BODY',
    });
    await call(app.port, { path: '/api/stats?secret=PRIVATE-QUERY' });
    const all = logs.join('\n');
    for (const secret of ['PRIVATE-BODY', 'PRIVATE-TOKEN', 'PRIVATE-QUERY', 'secret-ish', 'async ']) {
      assert.equal(all.includes(secret), false, secret);
    }
  });

  await t.test('it refuses to bind anywhere but 127.0.0.1', async () => {
    for (const host of ['0.0.0.0', '::1', 'localhost', '192.0.2.1']) {
      await assert.rejects(runner.start({ host, functions: {} }), /loopback-only/);
    }
    assert.equal(app.server.address().address, '127.0.0.1');
    assert.equal(app.url.startsWith('http://127.0.0.1:'), true);
  });

  await t.test('the port is PORT from the environment, else 8787', async (t) => {
    const cases = [['8787', {}], ['0', { PORT: '0' }], ['1234', { PORT: '1234' }], ['8787', { PORT: 'abc' }], ['8787', { PORT: '70000' }]];
    for (const [expected, env] of cases) {
      assert.equal(runner.envNumber(env, 'PORT', 8787, 65535), Number(expected), JSON.stringify(env));
    }
    useEnv(t, { PORT: '0' });
    const viaEnv = await runner.start({ functions: {}, log: () => {} });
    t.after(() => viaEnv.stop());
    assert.notEqual(viaEnv.port, 8787);
  });

  await t.test('without UPSTASH_REDIS_REST_URL nothing is wrapped', () => {
    assert.equal(globalThis.fetch, fetchBefore);
    assert.equal(runner.installFetchAdapter(new runner.RedisClient(null), { log: () => {} }), null);
    assert.equal(globalThis.fetch, fetchBefore);
  });

  for (const [what, vars] of [
    ['KV_REST_API_URL', { UPSTASH_REDIS_REST_URL: undefined, KV_REST_API_URL: 'https://deepflux-vm.upstash.io', KV_REST_API_TOKEN: undefined }],
    ['KV_REST_API_TOKEN', { UPSTASH_REDIS_REST_URL: undefined, KV_REST_API_URL: undefined, KV_REST_API_TOKEN: 'kv-secret' }],
    // The adapter is off for a value that is not a URL, too: same refusal.
    ['KV_REST_API_TOKEN and a UPSTASH_REDIS_REST_URL that is not a URL', {
      UPSTASH_REDIS_REST_URL: 'not a url', KV_REST_API_URL: undefined, KV_REST_API_TOKEN: 'kv-secret',
    }],
  ]) {
    await t.test(`it refuses to start with only ${what}: fetch would not be wrapped`, async (t) => {
      // The functions fall back to the KV_REST_API_* pair (the Vercel
      // Marketplace names), so with it set alone they would call the real
      // Upstash over the internet instead of the Redis on this machine.
      useEnv(t, vars);
      const fetchBefore = globalThis.fetch;
      const err = await startRefusing({ port: 0, functions: {}, log: () => {} });
      assert.ok(err instanceof Error, 'it started');
      assert.match(err.message, /^KV_REST_API_URL or KV_REST_API_TOKEN is set and UPSTASH_REDIS_REST_URL is unset or not a URL: /);
      assert.equal(err.message.includes('kv-secret'), false, 'the line names the variables, never their values');
      assert.equal(globalThis.fetch, fetchBefore, 'nothing was wrapped');
    });
  }

  await t.test('without any KV_REST_API_* name a UPSTASH_REDIS_REST_URL that is not a URL is not a refusal: the functions answer "not configured"', async (t) => {
    useEnv(t, { UPSTASH_REDIS_REST_URL: 'not a url', KV_REST_API_URL: undefined, KV_REST_API_TOKEN: undefined });
    const fetchBefore = globalThis.fetch;
    const started = await startRefusing({ port: 0, functions: {}, log: () => {} });
    assert.equal(started instanceof Error, false, 'it started');
    assert.equal(globalThis.fetch, fetchBefore, 'nothing is wrapped, and nobody sends');
  });

  await t.test('the four function files are loaded from ../api, once', () => {
    const first = runner.loadFunctions();
    assert.deepEqual(Object.keys(first), ['download', 'heartbeat', 'room', 'stats']);
    for (const fn of Object.values(first)) assert.equal(typeof fn, 'function');
    assert.equal(runner.loadFunctions().download, first.download);
  });

  await t.test('stop() closes the port, lets in-flight requests finish, and ends within the grace period', async () => {
    const slow = await runner.start({
      port: 0, functions: fourTimes(behaviour), functionTimeoutMs: 60000, shutdownGraceMs: 2000, log: () => {},
    });
    const inFlight = call(slow.port, { path: '/api/stats?behaviour=answer-late' });   // answers after 300 ms
    await sleep(50);
    await slow.stop();
    assert.deepEqual(JSON.parse((await inFlight).text), { late: true });
    await assert.rejects(call(slow.port, { path: '/api/stats' }));

    const stuck = await runner.start({
      port: 0, functions: fourTimes(behaviour), functionTimeoutMs: 60000, shutdownGraceMs: 300, log: () => {},
    });
    const never = call(stuck.port, { path: '/api/stats?behaviour=hang' }).then(() => 'complete', (err) => err.code || err.message);
    await sleep(50);
    const started = Date.now();
    await stuck.stop();
    const elapsed = Date.now() - started;
    assert.ok(elapsed >= 250 && elapsed < 5000, `stop took ${elapsed} ms`);
    assert.notEqual(await never, 'complete');
    await assert.rejects(call(stuck.port, { path: '/api/stats' }));
  });

  await t.test('an error on the server itself is one log line and a clean stop', async (t) => {
    // After listen() there is no 'error' listener on the server any more, and
    // an unlistened 'error' event would kill the process. It must stop instead:
    // the same end state as a crash under Restart=always, but in-flight
    // requests finish and the exit status is 0.
    const own = [];
    const fragile = await runner.start({ port: 0, functions: fourTimes(behaviour), log: (line) => own.push(line) });
    t.after(() => fragile.stop());
    own.length = 0;                         // the start-up line is not what is under test
    fragile.server.emit('error', new Error('injected server error'));
    await fragile.stop();                    // resolves once the port is closed
    assert.deepEqual(own, ['server error (injected server error); stopping']);
    await assert.rejects(call(fragile.port, { path: '/api/stats' }), 'nothing listens any more');
  });
});

// ----------------------------------------------------------- Redis client

test('the Redis client', { timeout: 120000 }, async (t) => {
  await t.test('parseRedisUrl', () => {
    assert.deepEqual(runner.parseRedisUrl('redis://:pw@127.0.0.1:6381/0'), {
      host: '127.0.0.1', port: 6381, username: '', password: 'pw', db: 0,
    });
    assert.deepEqual(runner.parseRedisUrl('redis://127.0.0.1'), { host: '127.0.0.1', port: 6379, username: '', password: '', db: 0 });
    const ipv6 = runner.parseRedisUrl('redis://default:pw@[::1]:6381/3');
    assert.equal(ipv6.host, '::1');
    assert.equal(ipv6.port, 6381);
    assert.equal(ipv6.db, 3);
    assert.equal(runner.parseRedisUrl('redis://:p%40ss%3Aword@host').password, 'p@ss:word');
    for (const bad of ['https://example.com', 'rediss://example.com', 'redis://host/notanumber', 'redis://:pw@host:99999', 'redis://:p%zz@host', '', undefined]) {
      assert.equal(runner.parseRedisUrl(bad), null, String(bad));
    }
  });

  await t.test('encodeCommand uses byte lengths and stringifies numbers', () => {
    assert.equal(String(runner.encodeCommand(['INCR', 'df:dl:total'])), '*2\r\n$4\r\nINCR\r\n$11\r\ndf:dl:total\r\n');
    assert.equal(
      String(runner.encodeCommand(['SET', 'df:s', 'é', 'EX', 120])),
      '*5\r\n$3\r\nSET\r\n$4\r\ndf:s\r\n$2\r\né\r\n$2\r\nEX\r\n$3\r\n120\r\n',
    );
  });

  await t.test('parseReply reads every reply type to the end', () => {
    const parse = (text) => runner.parseReply(Buffer.from(text, 'utf8'));
    assert.deepEqual(parse('+OK\r\n'), { reply: 'OK', consumed: 5 });
    assert.deepEqual(parse(':-3\r\n'), { reply: -3, consumed: 5 });
    assert.deepEqual(parse('$-1\r\n'), { reply: null, consumed: 5 });
    assert.deepEqual(parse('$3\r\nfoo\r\ntrailing'), { reply: 'foo', consumed: 9 });
    assert.deepEqual(parse('$2\r\né\r\n'), { reply: 'é', consumed: 8 }, 'byte length, UTF-8 text');
    assert.equal(parse('-ERR nope\r\n').reply.message, 'ERR nope');
    assert.deepEqual(parse('*0\r\n'), { reply: [], consumed: 4 });
    assert.deepEqual(parse('*-1\r\n'), { reply: null, consumed: 5 });
    assert.deepEqual(parse('*2\r\n*1\r\n$-1\r\n:7\r\n'), { reply: [[null], 7], consumed: 17 });
    for (const partial of ['$5\r\nab', '$5\r\nabcde', '*2\r\n$1\r\na\r\n', '*', '*2\r\n', '']) {
      assert.equal(parse(partial), null, JSON.stringify(partial));
    }
    assert.throws(() => parse('Xwhat\r\n'), /unexpected reply type/);
    assert.throws(() => parse('$5\r\nabcdeXX'), /bad bulk string/);
    assert.throws(() => parse('$99999999999\r\n'), /oversized/);
    assert.throws(() => parse('$x\r\n'), /bad bulk length/);
  });

  await t.test('AUTH and SELECT are sent before the first command', async (t) => {
    const fake = await startFakeRedis({ password: 'redis-secret' });
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(`redis://:redis-secret@127.0.0.1:${fake.port}/2`));
    t.after(() => client.close());
    assert.equal(await client.send(['GET', 'df:nothing']), null);
    assert.deepEqual(fake.received.slice(0, 3), [['AUTH', 'redis-secret'], ['SELECT', '2'], ['GET', 'df:nothing']]);
  });

  await t.test('no AUTH without a password; a username is sent with it', async (t) => {
    const open = await startFakeRedis();
    t.after(() => open.close());
    const anonymous = new runner.RedisClient(runner.parseRedisUrl(`redis://127.0.0.1:${open.port}`));
    t.after(() => anonymous.close());
    await anonymous.send(['PING']);
    assert.deepEqual(open.received[0], ['PING']);

    const fake = await startFakeRedis({ password: 'redis-secret' });
    t.after(() => fake.close());
    const named = new runner.RedisClient(runner.parseRedisUrl(`redis://default:redis-secret@127.0.0.1:${fake.port}`));
    t.after(() => named.close());
    await named.send(['PING']);
    assert.deepEqual(fake.received.slice(0, 2), [['AUTH', 'default', 'redis-secret'], ['PING']]);
  });

  await t.test('every reply type', async (t) => {
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url));
    t.after(() => client.close());
    assert.equal(await client.send(['SET', 'df:s', '1']), 'OK');
    assert.equal(await client.send(['INCR', 'df:dl:total']), 1);
    assert.equal(await client.send(['INCR', 'df:dl:total']), 2);
    assert.equal(await client.send(['GET', 'df:s']), '1');
    assert.equal(await client.send(['GET', 'df:missing']), null);
    assert.equal(await client.send(['ZCARD', 'df:online']), 0);
    await client.send(['SET', 'df:words', 'hello']);
    await assert.rejects(client.send(['INCR', 'df:words']), { message: 'ERR value is not an integer or out of range' });
    await client.send(['ZADD', 'df:online', 1, 'a']);
    await assert.rejects(client.send(['GET', 'df:online']), { message: WRONGTYPE });
    assert.equal(await client.send(['PING']), 'PONG', 'still in step after the errors');
  });

  await t.test('commands sent together are answered in order', async (t) => {
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url));
    t.after(() => client.close());
    const replies = await Promise.all(Array.from({ length: 50 }, () => client.send(['INCR', 'df:dl:total'])));
    assert.deepEqual(replies, Array.from({ length: 50 }, (_, i) => i + 1));
  });

  await t.test('a command sent while an earlier one has no reply yet is still written', async (t) => {
    // Regression: the first command sits at the head of the queue until its
    // reply arrives. A queue walk that stops there never sends the second one.
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url), { timeoutMs: 1000 });
    t.after(() => client.close());
    assert.equal(await client.send(['PING']), 'PONG', 'connected and idle');
    const first = client.send(['INCR', 'df:dl:total']);
    const second = client.send(['INCR', 'df:dl:total']);
    const third = client.send(['GET', 'df:dl:total']);
    assert.deepEqual(await Promise.all([first, second, third]), [1, 2, '2']);
  });

  await t.test('bulk strings are sent with byte lengths', async (t) => {
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url));
    t.after(() => client.close());
    const json = JSON.stringify({ token: 't', blob: 'héllo ☃ 中 "quoted"' });
    assert.ok(Buffer.byteLength(json) > json.length, 'the sample really is multi-byte');
    assert.equal(await client.send(['SET', 'df:room:uni', json]), 'OK');
    assert.equal(fake.store.get('df:room:uni').value, json);
    assert.equal(await client.send(['GET', 'df:room:uni']), json);
  });

  await t.test('a connection that drops fails the commands in flight; they are not re-sent', async (t) => {
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const logs = [];
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url), { log: (line) => logs.push(line) });
    t.after(() => client.close());
    // The INCR runs, but its reply is lost with the connection.
    await assert.rejects(client.send(['DEBUG', 'DROP-AFTER', 'INCR', 'df:dl:total']), { message: 'redis connection lost' });
    assert.equal(await client.send(['GET', 'df:dl:total']), '1', 'executed once, not again on the new connection');
    // The INCR reached Redis once, inside the DEBUG command; none was sent on its own.
    assert.equal(fake.received.filter((args) => args[0] === 'DEBUG' && args[1] === 'DROP-AFTER').length, 1);
    assert.equal(fake.received.filter((args) => args[0] === 'INCR').length, 0);
    assert.ok(logs.includes('redis: ready'));
    assert.ok(logs.some((line) => /^redis: connection lost \(.+\); reconnecting$/.test(line)), logs.join(' | '));
    assert.ok(logs.includes('redis: back online'));
  });

  await t.test('a wrong password fails every waiting command at once', async (t) => {
    const fake = await startFakeRedis({ password: 'correct-horse' });
    t.after(() => fake.close());
    const logs = [];
    const client = new runner.RedisClient(runner.parseRedisUrl(`redis://:hunter2-wrong@127.0.0.1:${fake.port}`), {
      timeoutMs: 10000,
      log: (line) => logs.push(line),
    });
    t.after(() => client.close());
    const started = Date.now();
    const results = await Promise.allSettled([client.send(['GET', 'df:a']), client.send(['GET', 'df:b'])]);
    assert.ok(Date.now() - started < 5000, 'failed by the server, not by the 10 s timeout');
    for (const result of results) assert.match(result.reason.message, /^WRONGPASS/);
    assert.equal(logs.filter((line) => /WRONGPASS/.test(line)).length, 1, 'one line, however long it stays wrong');
    assert.equal(logs.join('\n').includes('hunter2-wrong'), false, 'the password itself is never logged');
    assert.equal(logs.join('\n').includes('correct-horse'), false);
  });

  await t.test('a Redis that takes the connection but never answers AUTH is let go after the command timeout', async (t) => {
    // Regression: the handshake used to have no deadline. The socket then
    // stayed open for good, and each command failed only by its own timer.
    let connections = 0;
    const sockets = new Set();
    const silent = net.createServer((socket) => {
      connections += 1;
      sockets.add(socket);
      socket.on('error', () => {});         // the client drops these on purpose
      socket.on('close', () => sockets.delete(socket));
      socket.on('data', () => {});          // AUTH arrives, nothing is ever answered
    });
    await new Promise((resolve, reject) => {
      silent.once('error', reject);
      silent.listen(0, '127.0.0.1', () => { silent.removeListener('error', reject); resolve(); });
    });
    const logs = [];
    const client = new runner.RedisClient(runner.parseRedisUrl(`redis://:redis-secret@127.0.0.1:${silent.address().port}`), {
      timeoutMs: 200,
      log: (line) => logs.push(line),
    });
    t.after(async () => {
      client.close();
      for (const socket of sockets) socket.destroy();
      await new Promise((resolve) => silent.close(resolve));
    });

    await assert.rejects(client.send(['GET', 'df:a']), /redis timeout|redis connection lost/);
    // The first socket is dropped (the server side sees it go) and the client
    // tries again from scratch: a second connection, dropped in turn.
    const deadline = Date.now() + 5000;
    while (sockets.size > 0 || connections < 2) {
      assert.ok(Date.now() < deadline, `still held: ${sockets.size} socket at the server after ${connections} connection(s)`);
      await sleep(20);
    }
    assert.ok(logs.includes('redis: not available (handshake timeout); retrying'), logs.join(' | '));
    assert.equal(logs.filter((line) => /handshake timeout/.test(line)).length, 1, 'one line while it stays down');
    assert.equal(logs.some((line) => /redis: (ready|back online)/.test(line)), false);
  });

  await t.test('it reconnects when Redis comes back', async (t) => {
    const first = await startFakeRedis();
    const port = first.port;
    await first.close();                         // nothing listens on the port now
    const logs = [];
    const client = new runner.RedisClient(runner.parseRedisUrl(`redis://127.0.0.1:${port}`), { timeoutMs: 400, log: (line) => logs.push(line) });
    t.after(() => client.close());
    await assert.rejects(client.send(['GET', 'df:a']), /redis timeout|redis connection lost/);

    // Wait for the first connection attempt to fail (Windows takes a couple of
    // seconds to report a refused loopback connection), then bring Redis back.
    const deadline = Date.now() + 15000;
    while (!(client.socket === null && client.attempts > 0)) {
      assert.ok(Date.now() < deadline, 'the connection attempt never failed');
      await sleep(20);
    }
    const second = await startFakeRedis({ port });
    t.after(() => second.close());

    let reply = null;
    for (;;) {
      reply = await client.send(['SET', 'df:a', 'back']).catch((err) => err.message);
      if (reply === 'OK') break;
      assert.ok(Date.now() < deadline, `still failing: ${reply}`);
    }
    assert.equal(await client.send(['GET', 'df:a']), 'back');
    assert.equal(logs.filter((line) => line.startsWith('redis: not available')).length, 1, 'one line while it stays down');
    assert.ok(logs.includes('redis: back online'), logs.join(' | '));
  });

  await t.test('a command never waits longer than its timeout when Redis is down', async (t) => {
    const gone = await startFakeRedis();
    const port = gone.port;
    await gone.close();
    const client = new runner.RedisClient(runner.parseRedisUrl(`redis://127.0.0.1:${port}`), { timeoutMs: 250, log: () => {} });
    t.after(() => client.close());
    const started = Date.now();
    await assert.rejects(client.send(['GET', 'df:a']), /redis timeout|redis connection lost/);
    assert.ok(Date.now() - started < 3000);

    await assert.rejects(new runner.RedisClient(null).send(['GET', 'df:a']), { message: 'redis not configured' });
    const closed = new runner.RedisClient(runner.parseRedisUrl(`redis://127.0.0.1:${port}`), { log: () => {} });
    closed.close();
    await assert.rejects(closed.send(['GET', 'df:a']), { message: 'redis client closed' });
  });

  await t.test('array replies are read to the end', async (t) => {
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url), { timeoutMs: 2000 });
    t.after(() => client.close());
    const raw = (text) => client.send(['DEBUG', 'REPLY', text]);
    assert.deepEqual(await raw('*0\r\n'), []);
    assert.deepEqual(await raw('*-1\r\n'), null);
    assert.deepEqual(await raw('*2\r\n$1\r\na\r\n:1\r\n'), ['a', 1]);
    assert.deepEqual(await raw('*2\r\n*1\r\n$-1\r\n*0\r\n'), [[null], []]);
    assert.equal(await client.send(['PING']), 'PONG', 'the connection is still in step');
  });

  await t.test('bytes that are not RESP2 drop the connection; the next command works on a new one', async (t) => {
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url), { timeoutMs: 2000 });
    t.after(() => client.close());
    await assert.rejects(client.send(['DEBUG', 'REPLY', 'Xwhat\r\n']), { message: 'redis connection lost' });
    assert.equal(await client.send(['SET', 'df:a', 'again']), 'OK');
  });

  await t.test('a flood of reply bytes is cut off at 1 MiB with one line; the next command works on a new connection', async (t) => {
    // Regression: MAX_BULK_BYTES bounds one bulk string, but the unread bytes
    // as a whole had no bound: a server that just keeps sending would grow
    // this buffer for as long as it liked.
    const fake = await startFakeRedis();
    t.after(() => fake.close());
    const logs = [];
    const client = new runner.RedisClient(runner.parseRedisUrl(fake.url), { timeoutMs: 2000, log: (line) => logs.push(line) });
    t.after(() => client.close());
    const raw = (text) => client.send(['DEBUG', 'REPLY', text]);

    // Well under the cap: read whole, as before.
    const fits = 'x'.repeat(512 * 1024);
    assert.equal(await raw(`$${Buffer.byteLength(fits)}\r\n${fits}\r\n`), fits);

    // Past it: one endless line, no CRLF in sight, so nothing can ever be
    // parsed out of it. The connection is dropped long before the 2 s timeout.
    const started = Date.now();
    await assert.rejects(raw(`+${'x'.repeat(1024 * 1024 + 64 * 1024)}`), /redis connection lost/);
    assert.ok(Date.now() - started < 1500, 'cut off by the cap, not by the command timeout');
    assert.ok(logs.some((line) => /^redis: connection lost \(oversized reply\); reconnecting$/.test(line)), logs.join(' | '));
    assert.equal(logs.filter((line) => /oversized reply/.test(line)).length, 1, 'one line');
    assert.equal(await client.send(['PING']), 'PONG', 'a new connection is in step');
  });
});

// ----------------------------------------------------- Upstash pipeline adapter

test('the Upstash pipeline adapter', { timeout: 120000 }, async (t) => {
  const fake = await startFakeRedis({ password: 'redis-secret' });
  const redis = new runner.RedisClient(runner.parseRedisUrl(fake.url));
  const BASE = 'https://deepflux-vm.upstash.io';
  const TOKEN = 'the-token';
  const calls = [];
  const spy = async (input, init) => {
    calls.push([input, init]);
    return new Response('from the real fetch', { status: 299 });
  };
  globalThis.fetch = spy;                     // what the adapter must hand other URLs to
  const wrapped = runner.createFetchAdapter({ redis, baseUrl: BASE, token: TOKEN });
  wrapped.install();
  t.after(() => { wrapped.restore(); globalThis.fetch = realFetch; redis.close(); return fake.close(); });

  const pipeline = (body, { headers = { Authorization: `Bearer ${TOKEN}` }, method = 'POST', url = `${BASE}/pipeline` } = {}) =>
    fetch(url, { method, headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body) });
  const json = async (response) => ({ status: response.status, type: response.headers.get('content-type'), body: await response.json() });
  const unauthorized = (outcome) => assert.deepEqual(outcome, { status: 401, type: 'application/json', body: { error: 'unauthorized' } });
  const invalid = (outcome) => assert.deepEqual(outcome, { status: 400, type: 'application/json', body: { error: 'invalid pipeline' } });
  const PROBE = { status: 200, type: 'application/json', body: [{ result: null }] };

  await t.test('without a base URL nothing is built and fetch stays as it was', () => {
    const before = globalThis.fetch;
    assert.equal(runner.createFetchAdapter({ redis, baseUrl: '', token: 'x' }), null);
    assert.equal(runner.createFetchAdapter({ redis, baseUrl: 'not a url', token: 'x' }), null);
    assert.equal(globalThis.fetch, before);
  });

  await t.test('a missing or wrong token is 401, and nothing reaches Redis', async () => {
    const wrongHeaders = [
      { Authorization: `Bearer ${TOKEN}x` },
      {},                                    // no header
      { Authorization: TOKEN },              // no scheme
      { Authorization: `Basic ${TOKEN}` },
      { authorization: `bearer ${TOKEN}` },  // the header name is case-insensitive, the scheme is not
    ];
    for (const headers of wrongHeaders) unauthorized(await json(await pipeline([['INCR', 'df:dl:total']], { headers })));
    unauthorized(await json(await fetch(`${BASE}/pipeline`, { method: 'POST', body: '[]' })));   // no init headers at all
    // The token is checked before anything else.
    unauthorized(await json(await pipeline([['INCR', 'df:dl:total']], { url: `${BASE}/get/df:x`, headers: { Authorization: 'Bearer nope' } })));
    assert.equal(fake.received.length, 0);
  });

  await t.test('no token configured means 401 for everyone', async (t) => {
    const bare = runner.createFetchAdapter({ redis, baseUrl: 'https://other.upstash.io', token: '' });
    bare.install();
    t.after(() => bare.restore());
    const response = await fetch('https://other.upstash.io/pipeline', { method: 'POST', headers: { Authorization: 'Bearer ' }, body: '[]' });
    unauthorized(await json(response));
  });

  await t.test('the right token with a wrong path, method or body type is 400', async () => {
    for (const url of [`${BASE}/get/df:dl:total`, `${BASE}//pipeline`, `${BASE}/pipeline/`, `${BASE}/`]) {
      invalid(await json(await pipeline([['GET', 'df:dl:total']], { url })));
    }
    invalid(await json(await fetch(`${BASE}/pipeline`, { method: 'GET', headers: { Authorization: `Bearer ${TOKEN}` } })));
    invalid(await json(await pipeline([['GET', 'df:dl:total']], { method: 'PUT' })));
    invalid(await json(await fetch(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${TOKEN}` }, body: new URLSearchParams('a=b') })));
    assert.equal(fake.received.length, 0);
  });

  await t.test('bodies that are not a known shape are refused before Redis', async () => {
    const refused = [
      'not json', '{}', '[[]]', '[null]', '[["GET"]]', '[[null]]', '[["get",null]]', '[["GET",null]]', '[["GET",{}]]',
      '[["GET","df:a","extra"]]', '[["GET","df:a"],["INCR"]]',
      '[["FLUSHALL"]]', '[["flushall"]]', '[["CONFIG","GET","*"]]', '[["EVAL","x","0"]]', '[["LPUSH","df:a","x"]]',
      // Object-member names must not slip through the allow-list as inherited entries.
      '[["__proto__","df:a"]]', '[["constructor","df:a"]]', '[["toString","other:key"]]', '[["hasOwnProperty"]]',
      '[["valueOf","df:a","extra","args"]]', '[["__defineGetter__","df:a"]]',
      '[["GET","other:key"]]', '[["GET","dfx:a"]]', '[["GET","DF:online"]]', '[["GET","df:"]]', '[["GET","df:a b"]]',
      '[["GET","df:a/b"]]', '[["GET","df:a\\nb"]]', '[["GET","df:a\u0000"]]',
      '[["INCR","df:a","df:b"]]', '[["ZADD","df:online","score"]]', '[["ZADD","df:online",1,"a",2]]',
      '[["ZREMRANGEBYSCORE","df:online",0]]', '[["DEL"]]', '[["DEL","df:a","other:b"]]',
      '[["SET","df:a","1","KEEPTTL"]]', '[["SET","df:a","1","EX","0"]]', '[["SET","df:a","1","EX","abc"]]',
      '[["SET","df:a","1","EX","120","XX"]]', '[["SET","df:a","1","GET"]]', '[["SET","df:a"]]',
      '[["ZADD","df:online",1e999,"a"]]', '[["ZADD","df:online",true,"a"]]',
      JSON.stringify([['GET', `df:${'a'.repeat(201)}`]]),
      JSON.stringify(Array.from({ length: 33 }, () => ['GET', 'df:a'])),
    ];
    for (const body of refused) {
      const response = await fetch(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${TOKEN}` }, body });
      invalid(await json(response));
    }
    assert.equal(fake.store.size, 0);
    assert.equal(fake.received.filter((args) => args[0] !== 'AUTH').length, 0);
  });

  await t.test('the shapes the functions send all pass', async () => {
    const commands = [
      ['incr', 'df:dl:total'],
      ['incr', 'df:dl:DeepFlUX7.6Setup.exe'],
      ['zadd', 'df:online', 1700000000000, 'id_1-a'],
      ['zremrangebyscore', 'df:online', 0, 1699999100000],
      ['zcard', 'df:online'],
      ['zrem', 'df:online', 'id_1-a'],
      ['get', 'df:dl:total'],
      ['set', 'df:room:a.b:c-d_e', '{"token":"t","blob":"x"}', 'EX', 120, 'NX'],
      ['get', 'df:room:a.b:c-d_e'],
      ['set', 'df:room:a.b:c-d_e', '{"token":"t","blob":"y"}', 'EX', 120],
      ['del', 'df:room:a.b:c-d_e'],
    ];
    const response = await pipeline(commands);
    assert.deepEqual(await json(response), {
      status: 200,
      type: 'application/json',
      body: [
        { result: 1 }, { result: 1 }, { result: 1 }, { result: 0 }, { result: 1 }, { result: 1 },
        { result: '1' }, { result: 'OK' }, { result: '{"token":"t","blob":"x"}' }, { result: 'OK' }, { result: 1 },
      ],
    });
    assert.ok(response instanceof Response, 'a real Response, so r.ok and r.json() work');
    assert.deepEqual(fake.received.slice(0, 2), [['AUTH', 'redis-secret'], ['INCR', 'df:dl:total']], 'verbs arrive upper-cased, after the handshake');

    // The longest key that passes, and one character more that does not.
    assert.deepEqual((await json(await pipeline([['GET', `df:${'a'.repeat(200)}`]]))).body, [{ result: null }]);
    invalid(await json(await pipeline([['GET', `df:${'a'.repeat(201)}`]])));
    assert.deepEqual((await json(await pipeline([]))).body, []);
  });

  await t.test('every reply type maps to its slot; an error only to its own', async () => {
    const outcome = await json(await pipeline([
      ['SET', 'df:s', 'not-a-number', 'EX', 120],
      ['INCR', 'df:dl:counter'],
      ['INCR', 'df:s'],                 // not an integer
      ['GET', 'df:s'],
      ['GET', 'df:missing'],            // nil
      ['ZADD', 'df:z', 1, 'a'],
      ['INCR', 'df:z'],                 // wrong kind of value
      ['ZCARD', 'df:z'],
    ]));
    assert.deepEqual(outcome, {
      status: 200,
      type: 'application/json',
      body: [
        { result: 'OK' },
        { result: 1 },
        { error: 'ERR value is not an integer or out of range' },
        { result: 'not-a-number' },
        { result: null },
        { result: 1 },
        { error: WRONGTYPE },
        { result: 1 },
      ],
    });
  });

  await t.test('a SET without an expiry is refused: nothing may be stored for good', async () => {
    // room.js sends SET key value EX 120, with or without NX, and nothing
    // else. A SET without EX would be a key that never expires, in a Redis
    // that is small and never evicts. Each of these is refused whole.
    for (const body of [
      '[["SET","df:room:a","x"]]',             // no options at all
      '[["SET","df:room:a","x","NX"]]',        // NX, but no expiry
      '[["SET","df:room:a","x","EX"]]',        // EX, but no seconds
      '[["SET","df:room:a","x","KEEPTTL"]]',   // keeps whatever expiry the key had
      '[["SET","df:room:a","x","EX","120","EX","120"]]',
    ]) {
      invalid(await json(await fetch(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${TOKEN}` }, body })));
    }
    assert.equal(fake.store.has('df:room:a'), false, 'nothing was stored');

    // The forms room.js sends pass, and what they store has an expiry.
    const value = JSON.stringify({ token: 't', blob: 'b' });
    assert.deepEqual((await json(await pipeline([['set', 'df:room:a', value, 'EX', 120, 'NX']]))).body, [{ result: 'OK' }]);
    assert.equal(typeof fake.store.get('df:room:a').expireAt, 'number');
    assert.deepEqual((await json(await pipeline([['set', 'df:room:a', value, 'EX', 120]]))).body, [{ result: 'OK' }]);
    assert.equal(typeof fake.store.get('df:room:a').expireAt, 'number');
  });

  await t.test('per-file download counters: 64 names per process, then an error in that slot; the total is never capped', async (t) => {
    // An adapter of its own: it starts with an empty budget. (One process runs
    // one adapter, which is what makes the budget a per-process limit.)
    const capped = runner.createFetchAdapter({ redis, baseUrl: BASE, token: TOKEN });
    capped.install();
    t.after(() => capped.restore());
    const run = async (commands) => json(await pipeline(commands));
    const totalBefore = Number(await redis.send(['GET', 'df:dl:total']));
    const name = (i) => `DeepFlux${i}.0Setup.exe`;

    // 64 names never seen before all pass. The total is incremented 64 times
    // on the way, and the 64th name still passes: the total is not one of them.
    // (INCR answers a number, as Upstash does.)
    for (let i = 0; i < 64; i += 1) {
      const outcome = await run([['INCR', 'df:dl:total'], ['INCR', `df:dl:${name(i)}`]]);
      assert.deepEqual(outcome.body, [{ result: totalBefore + i + 1 }, { result: 1 }], name(i));
    }
    // The 65th name is refused in its own slot and never reaches Redis. The
    // total in the same pipeline still counts.
    const before = fake.received.length;
    const outcome = await run([['INCR', 'df:dl:total'], ['INCR', `df:dl:${name(64)}`]]);
    assert.equal(outcome.status, 200);
    assert.deepEqual(outcome.body, [{ result: totalBefore + 65 }, { error: 'download counter cap' }]);
    assert.deepEqual(fake.received.slice(before), [['INCR', 'df:dl:total']]);
    assert.equal(await redis.send(['GET', `df:dl:${name(64)}`]), null, 'nothing was stored for it');

    // A name that was let through keeps counting.
    assert.deepEqual((await run([['INCR', `df:dl:${name(0)}`]])).body, [{ result: 2 }]);
    // Only INCR is held back: a read of a name past the budget still goes to Redis.
    assert.deepEqual((await run([['GET', `df:dl:${name(64)}`]])).body, [{ result: null }]);
    assert.deepEqual(fake.received.slice(-1), [['GET', `df:dl:${name(64)}`]]);
  });

  await t.test('non-ASCII values round-trip by byte length', async () => {
    const value = JSON.stringify({ token: 'héllo', blob: '☃ 中文 "quoted" \\ / <tag>' });
    const outcome = await json(await pipeline([['SET', 'df:room:uni', value, 'EX', 120], ['GET', 'df:room:uni']]));
    assert.deepEqual(outcome.body, [{ result: 'OK' }, { result: value }]);
    assert.equal(fake.store.get('df:room:uni').value, value);
  });

  await t.test('any other URL goes to the original fetch, untouched', async () => {
    const before = calls.length;
    const incrBefore = fake.received.filter((args) => args[0] === 'INCR').length;
    const headers = { Authorization: `Bearer ${TOKEN}`, 'Content-Type': 'application/json' };
    const body = JSON.stringify([['INCR', 'df:dl:total']]);
    const urls = [
      'https://example.com/pipeline',
      'http://deepflux-vm.upstash.io/pipeline',                      // other scheme: another origin
      'https://deepflux-vm.upstash.io:8443/pipeline',                // other port: another origin
      'https://deepflux-vm.upstash.io.evil.example/pipeline',
      'not a url',
    ];
    const sent = [];
    for (const url of urls) {
      const init = { method: 'POST', headers, body };
      sent.push([url, init]);
      assert.equal((await fetch(url, init)).status, 299, url);
    }
    assert.deepEqual(calls.slice(before), sent, 'the same input and init objects, nothing added');
    assert.equal(fake.received.filter((args) => args[0] === 'INCR').length, incrBefore, 'none of these reached Redis');
  });

  await t.test('Request objects, URL objects and every header shape are understood', async () => {
    const body = JSON.stringify([['GET', 'df:probe']]);
    const cases = [
      [new Request(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${TOKEN}` } }), { body }],
      [new URL(`${BASE}/pipeline`), { method: 'POST', headers: new Headers({ Authorization: `Bearer ${TOKEN}` }), body }],
      [`${BASE}/pipeline`, { method: 'post', headers: [['Authorization', `Bearer ${TOKEN}`]], body }],
      [`${BASE}/pipeline`, { method: 'POST', headers: new Headers({ Authorization: `Bearer ${TOKEN}` }), body: Buffer.from(body) }],
    ];
    for (const [input, init] of cases) {
      assert.deepEqual(await json(await fetch(input, init)), PROBE);
    }
    // A body that lives on the Request object is a stream: not read, so refused.
    const streamed = new Request(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${TOKEN}` }, body });
    invalid(await json(await fetch(streamed)));
  });

  await t.test('installFetchAdapter reads the environment the way the functions do', async (t) => {
    useEnv(t, { UPSTASH_REDIS_REST_URL: BASE, KV_REST_API_TOKEN: 'kv-token' });    // no UPSTASH_REDIS_REST_TOKEN
    const logs = [];
    const second = runner.installFetchAdapter(redis, { log: (line) => logs.push(line) });
    t.after(() => second.restore());
    assert.notEqual(second, null, 'the URL alone switches the adapter on');
    const kv = await fetch(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: 'Bearer kv-token' }, body: '[["GET","df:probe"]]' });
    assert.deepEqual(await json(kv), PROBE);
    const other = await fetch(`${BASE}/pipeline`, { method: 'POST', headers: { Authorization: `Bearer ${TOKEN}` }, body: '[]' });
    unauthorized(await json(other));
    assert.deepEqual(logs, []);
  });

  await t.test('a base URL that fails the functions\' pin is warned about once', async (t) => {
    useEnv(t, { UPSTASH_REDIS_REST_URL: 'https://redis.example.com', UPSTASH_REDIS_REST_TOKEN: 'never-log-me' });
    const logs = [];
    const third = runner.installFetchAdapter(redis, { log: (line) => logs.push(line) });
    t.after(() => third.restore());
    assert.equal(logs.length, 1);
    assert.match(logs[0], /not an https:\/\/\*\.upstash\.io address/);
    assert.equal(logs[0].includes('never-log-me'), false);
  });

  await t.test('with no token at all, one start-up line says what that means', async (t) => {
    useEnv(t, { UPSTASH_REDIS_REST_URL: BASE, UPSTASH_REDIS_REST_TOKEN: undefined, KV_REST_API_TOKEN: undefined });
    const logs = [];
    const untokened = runner.installFetchAdapter(redis, { log: (line) => logs.push(line) });
    t.after(() => untokened.restore());
    assert.deepEqual(logs, [
      'no UPSTASH_REDIS_REST_TOKEN and no KV_REST_API_TOKEN: the functions will answer "not configured", and any pipeline would be answered 401',
    ]);
    // And that is the answer a pipeline gets.
    unauthorized(await json(await pipeline([['INCR', 'df:dl:total']], { headers: { Authorization: 'Bearer ' } })));
  });

  await t.test('with Redis out of reach the pipeline still answers, one error per command', async (t) => {
    const gone = await startFakeRedis();
    const port = gone.port;
    await gone.close();
    const down = new runner.RedisClient(runner.parseRedisUrl(`redis://127.0.0.1:${port}`), { timeoutMs: 250 });
    t.after(() => down.close());
    const downAdapter = runner.createFetchAdapter({ redis: down, baseUrl: BASE, token: 't' });
    downAdapter.install();

    const started = Date.now();
    const outcome = await json(await fetch(`${BASE}/pipeline`, {
      method: 'POST', headers: { Authorization: 'Bearer t' }, body: '[["INCR","df:a"],["ZCARD","df:online"]]',
    }));
    assert.equal(outcome.status, 200);
    assert.equal(outcome.body.length, 2);
    for (const slot of outcome.body) assert.match(slot.error, /redis timeout|redis connection lost/);
    assert.ok(Date.now() - started < 3000);

    const none = runner.createFetchAdapter({ redis: new runner.RedisClient(null), baseUrl: BASE, token: 't' });
    none.install();
    // Each adapter captures the fetch it finds, so they must come off in
    // reverse order for the one underneath to be put back.
    t.after(() => { none.restore(); downAdapter.restore(); });
    const outcomeNone = await json(await fetch(`${BASE}/pipeline`, {
      method: 'POST', headers: { Authorization: 'Bearer t' }, body: '[["INCR","df:a"]]',
    }));
    assert.deepEqual(outcomeNone, { status: 200, type: 'application/json', body: [{ error: 'redis not configured' }] });
  });

  await t.test('restore() puts the original fetch back', () => {
    wrapped.restore();
    assert.equal(globalThis.fetch, spy);
    wrapped.install();
  });
});

// ---------------------------------- the real function files, over real HTTP

test('integration: the real function files in ../api', { timeout: 120000 }, async (t) => {
  const TOKEN = crypto.randomBytes(16).toString('hex');
  const REDIS_PASSWORD = `redis-${crypto.randomBytes(8).toString('hex')}`;
  const fake = await startFakeRedis({ password: REDIS_PASSWORD });
  const logs = [];
  // Any fetch that would leave this process fails the test: the fake Upstash
  // base must be answered inside the runner, never contacted.
  const outside = [];
  const tripwire = (input) => {
    outside.push(String(input && input.url ? input.url : input));
    throw new Error('a test tried to reach the network');
  };
  globalThis.fetch = tripwire;
  useEnv(t, {
    UPSTASH_REDIS_REST_URL: 'https://deepflux-vm.upstash.io',
    UPSTASH_REDIS_REST_TOKEN: TOKEN,
    DEEPFLUX_REDIS_URL: fake.url,
  });
  const app = await runner.start({ port: 0, log: (line) => logs.push(line), redisTimeoutMs: 2000 });
  const admin = new runner.RedisClient(runner.parseRedisUrl(fake.url));
  t.after(async () => {
    await app.stop();
    admin.close();
    globalThis.fetch = realFetch;
    await fake.close();
  });

  const get = (requestPath, headers) => call(app.port, { path: requestPath, headers });
  const readJson = async (requestPath, headers) => {
    const res = await get(requestPath, headers);
    return { res, json: JSON.parse(res.text) };
  };
  const post = (requestPath, payload) => postJson(app.port, requestPath, payload);
  const redisGet = (key) => admin.send(['GET', key]);
  const FIRST_BLOB = 'tcp://203.0.113.7:9000 {"note":"héllo ☃ 中"}';

  await t.test('download: counts, then 302 to the file under /deepflux/', async () => {
    for (const f of ['DeepFlux10.0Setup.exe', 'DeepFlUX7.6Setup.exe', 'DeepFlux-1.4.16-Android.apk']) {
      const res = await get(`/api/download?f=${encodeURIComponent(f)}`);
      assert.equal(res.status, 302, f);
      assert.equal(res.headers.location, `/deepflux/${encodeURIComponent(f)}`);
      assert.equal(res.headers['cache-control'], 'no-store');
      assert.equal(res.text, '');
    }
    assert.equal(await redisGet('df:dl:total'), '3');
    assert.equal(await redisGet('df:dl:DeepFlux10.0Setup.exe'), '1');
    assert.equal(await redisGet('df:dl:DeepFlUX7.6Setup.exe'), '1');
    assert.equal(await redisGet('df:dl:DeepFlux-1.4.16-Android.apk'), '1');
  });

  await t.test('download: a name outside FILE_RE is 400 "bad file" and is not counted', async () => {
    const names = ['', 'DeepFlux10.0Setup.exe.exe', 'DeepFlux.dmg', 'deepflux10.0setup.exe', '../DeepFlux10.0Setup.exe', 'DeepFlux-1.4.16-Android.apk.exe', 'DeepFlux10.0Setup.exe?x=1'];
    for (const f of names) {
      const res = await get(`/api/download?f=${encodeURIComponent(f)}`);
      assert.equal(res.status, 400, f);
      assert.equal(res.text, 'bad file');
    }
    assert.equal(await redisGet('df:dl:total'), '3');
  });

  await t.test('download: any method counts; HEAD is like GET without a body', async () => {
    const head = await call(app.port, { method: 'HEAD', path: '/api/download?f=DeepFlux10.0Setup.exe' });
    assert.equal(head.status, 302);
    assert.equal(head.headers.location, '/deepflux/DeepFlux10.0Setup.exe');
    assert.equal(head.text, '');
    assert.equal((await post('/api/download?f=DeepFlux10.0Setup.exe', '')).status, 302);
    assert.equal(await redisGet('df:dl:total'), '5');
  });

  await t.test('heartbeat: OPTIONS is 204 with the CORS headers', async () => {
    const res = await call(app.port, { method: 'OPTIONS', path: '/api/heartbeat' });
    assert.equal(res.status, 204);
    assert.equal(res.headers['access-control-allow-origin'], '*');
    assert.equal(res.headers['access-control-allow-headers'], 'content-type');
    assert.equal(res.headers['cache-control'], 'no-store');
    assert.equal(res.text, '');
  });

  await t.test('heartbeat: each install shows up in the online count', async () => {
    const beat = async (payload) => JSON.parse((await post('/api/heartbeat', payload)).text);
    assert.deepEqual(await beat({ id: 'inst-1', v: '1.0', os: 'win32' }), { ok: true, online: 1 });
    assert.deepEqual(await beat({ id: 'inst-2', v: '1.0', os: 'linux' }), { ok: true, online: 2 });
  });

  await t.test('heartbeat: a heartbeat prunes installs silent for 15 minutes', async () => {
    await admin.send(['ZADD', 'df:online', Date.now() - 16 * 60 * 1000, 'stale']);
    const res = await post('/api/heartbeat', { id: 'inst-1', v: '1.0', os: 'win32' });
    assert.deepEqual(JSON.parse(res.text), { ok: true, online: 2 });
    assert.equal(fake.store.get('df:online').members.has('stale'), false);
  });

  await t.test('heartbeat: leave brings the count back down', async () => {
    const leave = async (id) => JSON.parse((await post('/api/heartbeat', { id, v: '1.0', os: 'linux', leave: true })).text);
    assert.deepEqual(await leave('inst-2'), { ok: true, online: 1 });
    assert.deepEqual(await leave('inst-2'), { ok: true, online: 1 }, 'leaving twice is harmless');
    assert.deepEqual(await leave('inst-1'), { ok: true, online: 0 });
  });

  await t.test('heartbeat: other methods are 405; bad input gets the function\'s own answer', async () => {
    const getRes = await get('/api/heartbeat');
    assert.equal(getRes.status, 405);
    assert.deepEqual(JSON.parse(getRes.text), { ok: false });
    const head = await call(app.port, { method: 'HEAD', path: '/api/heartbeat' });
    assert.equal(head.status, 405);
    assert.equal(head.text, '');
    const malformed = await post('/api/heartbeat', '{nope');
    assert.equal(malformed.status, 200);
    assert.deepEqual(JSON.parse(malformed.text), { ok: false });
    const empty = await post('/api/heartbeat', '');
    assert.equal(empty.status, 400);
    assert.deepEqual(JSON.parse(empty.text), { ok: false, error: 'missing id' });
    assert.equal(fake.store.get('df:online').members.size, 0);
  });

  await t.test('heartbeat: the id is stripped to [A-Za-z0-9_-] by the function', async () => {
    const res = await post('/api/heartbeat', { id: 'a b/c!é', v: '1.0', os: 'win32' });
    assert.deepEqual(JSON.parse(res.text), { ok: true, online: 1 });
    assert.deepEqual([...fake.store.get('df:online').members.keys()], ['abc']);
    const gone = await post('/api/heartbeat', { id: 'abc', leave: true });
    assert.deepEqual(JSON.parse(gone.text), { ok: true, online: 0 });
  });

  await t.test('room: announce stores a pointer; GET returns only the blob', async () => {
    const announced = await post('/api/room', { action: 'announce', room: 'living-room', token: 'host-A', blob: FIRST_BLOB });
    assert.deepEqual(JSON.parse(announced.text), { ok: true });
    assert.equal(await redisGet('df:room:living-room'), JSON.stringify({ token: 'host-A', blob: FIRST_BLOB }));
    const { res, json } = await readJson('/api/room?room=living-room');
    assert.equal(res.status, 200);
    assert.equal(res.headers['cache-control'], 'no-store');
    assert.equal(res.headers['access-control-allow-origin'], '*');
    assert.deepEqual(json, { ok: true, blob: FIRST_BLOB });
    assert.equal(res.text.includes('host-A'), false, 'the token never leaves the server');
  });

  await t.test('room: a second host gets the live record instead of the slot', async () => {
    const res = await post('/api/room', { action: 'announce', room: 'living-room', token: 'host-B', blob: 'tcp://198.51.100.1:9000' });
    assert.deepEqual(JSON.parse(res.text), { ok: true, taken: true, blob: FIRST_BLOB });
    assert.equal(JSON.parse(await redisGet('df:room:living-room')).token, 'host-A', 'the slot was not overwritten');
    // The host itself may announce again: its own live slot is renewed.
    const again = await post('/api/room', { action: 'announce', room: 'living-room', token: 'host-A', blob: FIRST_BLOB });
    assert.deepEqual(JSON.parse(again.text), { ok: true });
    assert.equal(JSON.parse(await redisGet('df:room:living-room')).token, 'host-A');
  });

  await t.test('room: refresh renews only the host; leave removes only the host\'s slot', async () => {
    const act = async (payload) => JSON.parse((await post('/api/room', payload)).text);
    assert.deepEqual(await act({ action: 'refresh', room: 'living-room', token: 'host-A', blob: 'tcp://203.0.113.7:9000' }), { ok: true });
    assert.equal(JSON.parse(await redisGet('df:room:living-room')).blob, 'tcp://203.0.113.7:9000');
    assert.deepEqual(await act({ action: 'refresh', room: 'living-room', token: 'host-B', blob: 'tcp://198.51.100.1:9000' }), { ok: false, taken: true });
    assert.deepEqual(await act({ action: 'refresh', room: 'nowhere', token: 'host-B', blob: 'tcp://x' }), { ok: false, gone: true });
    // Someone else's leave is acknowledged but changes nothing.
    assert.deepEqual(await act({ action: 'leave', room: 'living-room', token: 'host-B' }), { ok: true });
    assert.notEqual(await redisGet('df:room:living-room'), null);
    assert.deepEqual(await act({ action: 'leave', room: 'living-room', token: 'host-A' }), { ok: true });
    assert.equal(await redisGet('df:room:living-room'), null);
    assert.deepEqual((await readJson('/api/room?room=living-room')).json, { ok: true, blob: null });
  });

  await t.test('room: myip is the first X-Forwarded-For value, else the peer address', async () => {
    const forwarded = await readJson('/api/room?mode=myip', { 'X-Forwarded-For': '203.0.113.9, 10.0.0.1' });
    assert.deepEqual(forwarded.json, { ok: true, ip: '203.0.113.9' });
    assert.deepEqual((await readJson('/api/room?mode=myip')).json, { ok: true, ip: '127.0.0.1' });
  });

  await t.test('room: OPTIONS, other methods and bad requests', async () => {
    const options = await call(app.port, { method: 'OPTIONS', path: '/api/room' });
    assert.equal(options.status, 204);
    assert.equal(options.headers['access-control-allow-origin'], '*');
    assert.equal(options.headers['access-control-allow-headers'], 'content-type');
    const put = await call(app.port, { method: 'PUT', path: '/api/room', body: '{}' });
    assert.equal(put.status, 405);
    assert.deepEqual(JSON.parse(put.text), { ok: false });
    assert.equal((await get('/api/room')).status, 400, 'GET without a room');
    assert.equal((await get('/api/room?room=')).status, 400);
    const unknown = await post('/api/room', { action: 'polka', room: 'r', token: 't', blob: 'b' });
    assert.equal(unknown.status, 400);
    assert.deepEqual(JSON.parse(unknown.text), { ok: false });
    const noBlob = await post('/api/room', { action: 'announce', room: 'r', token: 't' });
    assert.equal(noBlob.status, 400, 'announce needs a blob and a token');
    const malformed = await post('/api/room', '{nope');
    assert.equal(malformed.status, 200, 'malformed JSON is still a 200 for the app');
    assert.deepEqual(JSON.parse(malformed.text), { ok: false });
    assert.equal(await redisGet('df:room:r'), null, 'no failed request stored anything');
  });

  await t.test('room: ids keep only [A-Za-z0-9._:-] and still make valid keys', async () => {
    const res = await post('/api/room', { action: 'announce', room: 'My Room!/x', token: 'host A!', blob: 'tcp://x' });
    assert.deepEqual(JSON.parse(res.text), { ok: true });
    assert.deepEqual(JSON.parse(await redisGet('df:room:MyRoomx')), { token: 'hostA', blob: 'tcp://x' });
  });

  await t.test('stats: counts as numbers, no CORS, never cached, any method', async () => {
    const { res, json } = await readJson('/api/stats');
    assert.equal(res.status, 200);
    assert.deepEqual(json, { online: 0, downloads: 5 });
    assert.equal(res.headers['cache-control'], 'no-store');
    assert.equal(res.headers['access-control-allow-origin'], undefined);
    assert.equal((await call(app.port, { method: 'POST', path: '/api/stats', body: 'x' })).status, 200);
  });

  await t.test('download: past 64 distinct names in one process a new name is not stored; the total and the redirect go on', async (t) => {
    // A runner of its own, so its budget of names starts empty.
    const capped = await runner.start({ port: 0, log: () => {}, redisTimeoutMs: 2000 });
    t.after(() => capped.stop());
    const totalBefore = Number(await redisGet('df:dl:total'));
    for (let i = 0; i < 64; i += 1) {
      const res = await call(capped.port, { path: `/api/download?f=DeepFlux${i}.0Setup.exe` });
      assert.equal(res.status, 302);
      assert.equal(res.headers.location, `/deepflux/DeepFlux${i}.0Setup.exe`);
    }
    assert.equal(await redisGet('df:dl:DeepFlux63.0Setup.exe'), '1');
    // The 65th name: the download must never break, and it does not.
    const extra = await call(capped.port, { path: '/api/download?f=DeepFlux64.0Setup.exe' });
    assert.equal(extra.status, 302);
    assert.equal(extra.headers.location, '/deepflux/DeepFlux64.0Setup.exe');
    assert.equal(await redisGet('df:dl:DeepFlux64.0Setup.exe'), null, 'not stored: no permanent key for a made-up name');
    assert.equal(await redisGet('df:dl:total'), String(totalBefore + 65), 'the total counted every click');
  });

  await t.test('without the Upstash variables the functions answer "not configured" and touch no Redis', async (t) => {
    useEnv(t, { UPSTASH_REDIS_REST_URL: undefined, UPSTASH_REDIS_REST_TOKEN: undefined, DEEPFLUX_REDIS_URL: fake.url });
    const fetchBefore = globalThis.fetch;      // the suite app's own adapter, already in place
    const bare = await runner.start({ port: 0, log: () => {} });
    t.after(() => bare.stop());
    assert.equal(globalThis.fetch, fetchBefore, 'nothing is wrapped: fetch is exactly as it was');
    // The new app's own client still logs in to Redis when it starts; what
    // must never happen is a command that reads or writes data.
    const dataCommands = () => fake.received.filter((args) => args[0] !== 'AUTH').length;
    const before = dataCommands();
    const heartbeat = await postJson(bare.port, '/api/heartbeat', { id: 'inst-9' });
    assert.deepEqual(JSON.parse(heartbeat.text), { ok: false, reason: 'not-configured' });
    const stats = await call(bare.port, { path: '/api/stats' });
    assert.deepEqual(JSON.parse(stats.text), { online: null, downloads: null });
    const announce = await postJson(bare.port, '/api/room', { action: 'announce', room: 'r', token: 't', blob: 'b' });
    assert.deepEqual(JSON.parse(announce.text), { ok: false, reason: 'not-configured' });
    const lookup = await call(bare.port, { path: '/api/room?room=r' });
    assert.deepEqual(JSON.parse(lookup.text), { ok: false, reason: 'not-configured' });
    const download = await call(bare.port, { path: '/api/download?f=DeepFlux10.0Setup.exe' });
    assert.equal(download.status, 302, 'the download still works, uncounted');
    assert.equal(download.headers.location, '/deepflux/DeepFlux10.0Setup.exe');
    assert.equal(dataCommands(), before, 'no Redis command at all');
  });

  await t.test('with Redis down every function still answers, with its own fallback', async (t) => {
    const gone = await startFakeRedis();
    const port = gone.port;
    await gone.close();
    const downLogs = [];
    useEnv(t, { DEEPFLUX_REDIS_URL: `redis://127.0.0.1:${port}` });
    const down = await runner.start({ port: 0, log: (line) => downLogs.push(line), redisTimeoutMs: 400 });
    t.after(() => down.stop());
    const started = Date.now();
    const heartbeat = await postJson(down.port, '/api/heartbeat', { id: 'inst-9' });
    assert.deepEqual(JSON.parse(heartbeat.text), { ok: true, online: null });
    assert.equal((await call(down.port, { path: '/api/download?f=DeepFlux10.0Setup.exe' })).status, 302);
    const announce = await postJson(down.port, '/api/room', { action: 'announce', room: 'r', token: 't', blob: 'b' });
    assert.deepEqual(JSON.parse(announce.text), { ok: true, taken: true, blob: null });
    const stats = await call(down.port, { path: '/api/stats' });
    assert.deepEqual(JSON.parse(stats.text), { online: null, downloads: null });
    assert.ok(Date.now() - started < 10000, 'no request had to wait for the function timeout');
    assert.equal(downLogs.join('\n').includes('redis://'), false, 'the URL, with its password, is never logged');
  });

  await t.test('nothing was sent outside this process and no secret reached the log', async () => {
    assert.deepEqual(outside, []);
    const all = logs.join('\n');
    for (const secret of [TOKEN, REDIS_PASSWORD, 'host-A', 'inst-1', '203.0.113.7', FIRST_BLOB]) {
      assert.equal(all.includes(secret), false, secret);
    }
    for (const line of logs) assert.equal(line.includes('\n'), false, 'one line per message');
  });
});

// --------------------------------------------------- runner.js as a process

test('node runner.js as its own process', { timeout: 60000 }, async (t) => {
  const fake = await startFakeRedis();
  t.after(() => fake.close());
  const token = crypto.randomBytes(16).toString('hex');
  const child = spawn(process.execPath, [path.join(__dirname, 'runner.js')], {
    env: cleanEnv({
      PORT: '0',
      UPSTASH_REDIS_REST_URL: 'https://deepflux-vm.upstash.io',
      UPSTASH_REDIS_REST_TOKEN: token,
      DEEPFLUX_REDIS_URL: fake.url,
    }),
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = '';
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (text) => { output += text; });
  child.stderr.on('data', (text) => { output += text; });
  const exited = once(child, 'exit');
  // Whatever happens below, only this child is ever stopped, by its own handle.
  t.after(() => { if (child.exitCode === null && child.signalCode === null) child.kill(); });

  const deadline = Date.now() + 15000;
  let port = 0;
  for (;;) {
    const match = /listening on http:\/\/127\.0\.0\.1:(\d+)/.exec(output);
    if (match) {
      port = Number(match[1]);
      break;
    }
    if (child.exitCode !== null) throw new Error(`runner.js exited at start:\n${output}`);
    if (Date.now() > deadline) throw new Error(`runner.js did not start:\n${output}`);
    await sleep(50);
  }
  assert.notEqual(port, 0);

  const stats = await call(port, { path: '/api/stats' });
  assert.equal(stats.status, 200);
  assert.deepEqual(JSON.parse(stats.text), { online: 0, downloads: null });
  assert.equal((await call(port, { path: '/api/download.js' })).status, 404);
  assert.equal((await call(port, { path: '/api/nope' })).status, 404);
  assert.ok(output.includes('redis: ready'), output);

  assert.equal(child.kill('SIGTERM'), true);
  const [code, signal] = await exited;
  if (process.platform !== 'win32') {
    assert.equal(code, 0, 'a graceful SIGTERM ends with status 0');
    assert.equal(signal, null);
  }
  assert.equal(output.includes(token), false, 'the token never reaches the log');
  await assert.rejects(call(port, { path: '/api/stats' }), 'nothing listens any more');
});

test('node runner.js refuses an environment in which the functions would reach the real Upstash', { timeout: 60000 }, async (t) => {
  const fake = await startFakeRedis();
  t.after(() => fake.close());
  const kvToken = crypto.randomBytes(16).toString('hex');
  const child = spawn(process.execPath, [path.join(__dirname, 'runner.js')], {
    // The Vercel Marketplace names alone: the functions would use this pair
    // and send every command to the real Upstash, over the internet.
    env: cleanEnv({
      PORT: '0',
      KV_REST_API_URL: 'https://deepflux-vm.upstash.io',
      KV_REST_API_TOKEN: kvToken,
      DEEPFLUX_REDIS_URL: fake.url,
    }),
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let output = '';
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (text) => { output += text; });
  child.stderr.on('data', (text) => { output += text; });
  const exited = once(child, 'exit');
  // Whatever happens below, only this child is ever stopped, by its own handle.
  t.after(() => { if (child.exitCode === null && child.signalCode === null) child.kill(); });

  const deadline = Date.now() + 15000;
  while (child.exitCode === null && child.signalCode === null && !output.includes('listening on')) {
    assert.ok(Date.now() < deadline, `runner.js neither started nor refused:\n${output}`);
    await sleep(50);
  }
  if (child.exitCode === null && child.signalCode === null) {
    child.kill('SIGTERM');
    await exited;
    assert.fail(`runner.js started although fetch would not be wrapped:\n${output}`);
  }
  const [code, signal] = await exited;
  assert.equal(code, 1, output);
  assert.equal(signal, null);
  const lines = output.trim().split('\n');
  assert.equal(lines.length, 1, output);
  assert.match(lines[0], /^\d{4}-\d{2}-\d{2}T\S+Z could not start: KV_REST_API_URL or KV_REST_API_TOKEN is set and UPSTASH_REDIS_REST_URL is unset or not a URL: /);
  assert.equal(output.includes(kvToken), false, 'the token never reaches the log');
  assert.deepEqual(fake.received, [], 'the refusal comes before anything is opened, Redis included');
});

test('a runner that stops on a server error ends by itself, with status 0', { timeout: 60000 }, async (t) => {
  // start() in a process of its own, then the error from inside that process:
  // thrown from a timer, outside any promise, as Node itself would raise it.
  const script = `
    const runner = require(${JSON.stringify(path.join(__dirname, 'runner.js'))});
    runner.start({ port: 0, functions: {}, log: (line) => console.log(line) })
      .then((app) => setTimeout(() => app.server.emit('error', new Error('injected server error')), 0))
      .catch((err) => { console.error(err.message); process.exit(2); });
  `;
  const child = spawn(process.execPath, ['-e', script], { env: cleanEnv({ PORT: '0' }), stdio: ['ignore', 'pipe', 'pipe'] });
  let output = '';
  child.stdout.setEncoding('utf8');
  child.stderr.setEncoding('utf8');
  child.stdout.on('data', (text) => { output += text; });
  child.stderr.on('data', (text) => { output += text; });
  const exited = once(child, 'exit');
  // Whatever happens below, only this child is ever stopped, by its own handle.
  t.after(() => { if (child.exitCode === null && child.signalCode === null) child.kill(); });

  // Nothing is left on the event loop after the stop, so the process ends
  // without anyone calling process.exit(): systemd then starts it again.
  const deadline = Date.now() + 15000;
  while (child.exitCode === null && child.signalCode === null) {
    assert.ok(Date.now() < deadline, `the process did not end by itself after the stop:\n${output}`);
    await sleep(50);
  }
  const [code, signal] = await exited;
  assert.equal(code, 0, output);
  assert.equal(signal, null);
  assert.deepEqual(output.trim().split('\n').filter((line) => !/UPSTASH_REDIS_REST_URL is not set/.test(line)), ['server error (injected server error); stopping']);
});
