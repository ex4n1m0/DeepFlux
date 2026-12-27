#!/usr/bin/env node
// runner.js — runs the four DeepFlux API functions (../api/*.js) on a plain
// Node process, the way they ran on Vercel.
//
// The functions were written for Vercel's Node runtime and for Upstash Redis
// over REST, and they have to stay byte-identical. So instead of porting them,
// this runner gives them the platform they were written against:
//
//   * an Express-like req/res: req.query, req.body (the raw text) and
//     res.status/send/json/redirect on top of the native response;
//   * a loopback HTTP server that exposes exactly those four functions, with
//     the limits Vercel enforced from outside (64 KiB body, 15 s per call);
//   * an Upstash-shaped "/pipeline" endpoint, answered from a local Redis.
//     The functions pin their URL to *.upstash.io and call the global fetch().
//     The runner replaces globalThis.fetch once, at start, and answers requests
//     to that one origin itself; every other URL goes to the real fetch. The
//     one environment in which nothing would be wrapped although the functions
//     would still send (the KV_REST_API_* pair alone) is refused at start.
//
// No npm dependencies: Node 20 built-ins only. Listens on 127.0.0.1 only;
// Caddy reverse-proxies /api/ to it (see caddy-block.txt).

'use strict';

const http = require('node:http');
const net = require('node:net');
const path = require('node:path');
const crypto = require('node:crypto');

// ---------------------------------------------------------------- settings

const HOST = '127.0.0.1';                  // loopback only: Caddy is the only client
const DEFAULT_PORT = 8787;
const API_PREFIX = '/api/';
const FUNCTION_NAMES = ['download', 'heartbeat', 'room', 'stats'];
const API_DIR = path.join(__dirname, '..', 'api');
const BODY_LIMIT_BYTES = 64 * 1024;
const DEFAULT_FUNCTION_TIMEOUT_MS = 15 * 1000;
const DEFAULT_REDIS_TIMEOUT_MS = 3 * 1000;  // far below the function timeout, so a
                                            // dead Redis ends in the functions' own
                                            // fallbacks, not in a 500
const DEFAULT_SHUTDOWN_GRACE_MS = 5 * 1000;
const MAX_PIPELINE_COMMANDS = 32;

function log(message) {
  console.log(`${new Date().toISOString()} ${message}`);
}

// A whole number from the environment, or `fallback` when it is unset or not a
// usable number. PORT=0 is valid: it asks the system for a free port.
function envNumber(env, name, fallback, max = Number.MAX_SAFE_INTEGER) {
  const raw = env[name];
  if (raw === undefined || raw.trim() === '') return fallback;
  const value = Number(raw);
  return Number.isInteger(value) && value >= 0 && value <= max ? value : fallback;
}

// ------------------------------------------------------------- Redis client
//
// The functions need eight Redis commands on one connection, so the client
// stays this small. Two properties matter for correctness:
//   * bulk strings are sent with BYTE lengths: room.js stores JSON whose blob
//     may hold any Unicode text;
//   * a command that was already written to a socket which then dies is
//     failed, never re-sent. INCR sent twice would count a download twice.
//
// Protocol: RESP2 (https://redis.io/docs/latest/develop/reference/protocol-spec/).

const CRLF = Buffer.from('\r\n');
const MAX_BULK_BYTES = 16 * 1024 * 1024;   // far above anything the functions store
const MAX_BUFFER_BYTES = 1024 * 1024;      // unread reply bytes; the largest reply the
                                            // functions ever get is a few KiB (a room record)

// Numbers are stringified here, so callers can pass the functions' own args.
function encodeCommand(args) {
  const parts = [Buffer.from(`*${args.length}\r\n`, 'latin1')];
  for (const arg of args) {
    const bytes = Buffer.isBuffer(arg) ? arg : Buffer.from(String(arg), 'utf8');
    parts.push(Buffer.from(`$${bytes.length}\r\n`, 'latin1'), bytes, CRLF);
  }
  return Buffer.concat(parts);
}

// Parses the first reply in `buf` → { reply, consumed }, or null when `buf`
// holds only the beginning of a reply. reply is a string (+OK), a number (:n),
// a string or null ($... / $-1), an Error for "-ERR ..." (the caller decides
// what to do with it), or an array of those. Arrays are parsed all the way
// down, so no reply type can leave the parser waiting forever.
// Throws when the bytes are not RESP2.
function parseReply(buf) {
  const eol = buf.indexOf(CRLF);
  if (eol === -1) return null;
  const line = buf.toString('latin1', 1, eol);
  const afterLine = eol + 2;
  const number = (text, what) => {
    if (!/^-?\d+$/.test(text)) throw new Error(`redis sent a bad ${what}`);
    return Number(text);
  };
  switch (buf[0]) {
    case 0x2b:                                          // +simple string
      return { reply: line, consumed: afterLine };
    case 0x3a:                                          // :integer
      return { reply: number(line, 'integer'), consumed: afterLine };
    case 0x2d:                                          // -error
      return { reply: new Error(line), consumed: afterLine };
    case 0x24: {                                        // $bulk string, $-1 is nil
      const length = number(line, 'bulk length');
      if (length < -1) throw new Error('redis sent a bad bulk length');
      if (length === -1) return { reply: null, consumed: afterLine };
      const end = afterLine + length;
      if (end > MAX_BULK_BYTES) throw new Error('redis sent an oversized bulk string');
      if (buf.length < end + 2) return null;
      if (buf[end] !== 0x0d || buf[end + 1] !== 0x0a) throw new Error('redis sent a bad bulk string');
      return { reply: buf.toString('utf8', afterLine, end), consumed: end + 2 };
    }
    case 0x2a: {                                        // *array, *-1 is nil
      const count = number(line, 'array length');
      if (count < -1) throw new Error('redis sent a bad array length');
      if (count === -1) return { reply: null, consumed: afterLine };
      let position = afterLine;
      const items = [];
      for (let i = 0; i < count; i++) {
        const item = parseReply(buf.subarray(position));
        if (!item) return null;
        items.push(item.reply);
        position += item.consumed;
      }
      return { reply: items, consumed: position };
    }
    default:
      throw new Error(`redis sent an unexpected reply type (${buf[0]})`);
  }
}

class RedisClient {
  // config: { host, port, username, password, db } from parseRedisUrl(), or
  // null when DEEPFLUX_REDIS_URL is unset or unusable. With null every command
  // fails at once, which is what the functions' own fallbacks are for.
  constructor(config, { timeoutMs = DEFAULT_REDIS_TIMEOUT_MS, log = () => {} } = {}) {
    this.config = config;
    this.timeoutMs = timeoutMs;
    this.log = log;
    this.waiting = [];            // FIFO of { args, resolve, reject, timer, sent }
    this.socket = null;
    this.buffer = Buffer.alloc(0);
    this.handshakeLeft = 0;       // AUTH/SELECT replies still owed before commands
    this.reconnectTimer = null;
    this.handshakeTimer = null;
    this.attempts = 0;            // failed connections in a row, for the back-off
    this.ready = false;
    this.closed = false;
    this.wasUp = false;
    this.downLogged = false;
    this.lastErrorCode = '';
  }

  // Resolves with the reply, or rejects with an Error: a Redis error reply, a
  // lost connection, or no reply within timeoutMs.
  send(args) {
    if (!this.config) return Promise.reject(new Error('redis not configured'));
    if (this.closed) return Promise.reject(new Error('redis client closed'));
    return new Promise((resolve, reject) => {
      const entry = { args, resolve, reject, sent: false, timer: null };
      entry.timer = setTimeout(() => this.expire(entry), this.timeoutMs);
      this.waiting.push(entry);
      if (!this.socket) this.connect();
      this.flush();
    });
  }

  connect() {
    clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    const socket = net.connect({ host: this.config.host, port: this.config.port });
    this.socket = socket;
    this.lastErrorCode = '';               // each connection reports its own failure, if any
    socket.setNoDelay(true);
    socket.on('connect', () => { if (socket === this.socket) this.onConnected(socket); });
    socket.on('data', (chunk) => { if (socket === this.socket) this.onData(chunk); });
    // A socket must have an 'error' listener or the process would die. The
    // recovery itself happens on 'close', which always follows.
    socket.on('error', (err) => { this.lastErrorCode = err.code || err.message; });
    socket.on('close', () => { if (socket === this.socket) this.onClosed(); });
  }

  onConnected(socket) {
    // Password and database are negotiated first, on this same socket, so the
    // first command's reply still lands behind its own queue entry.
    const { username, password, db } = this.config;
    const hello = [];
    if (password) {
      hello.push(encodeCommand(username ? ['AUTH', username, password] : ['AUTH', password]));
      this.handshakeLeft += 1;
    }
    if (db !== 0) {
      hello.push(encodeCommand(['SELECT', String(db)]));
      this.handshakeLeft += 1;
    }
    if (hello.length > 0) {
      socket.write(Buffer.concat(hello));
      // A server that takes the connection but never answers AUTH or SELECT
      // must not hold it for good, with every queued command behind it. The
      // handshake gets the same deadline as a command; when it passes, the
      // socket is dropped and the usual reconnect follows.
      this.handshakeTimer = setTimeout(() => this.handshakeTimedOut(socket), this.timeoutMs);
      this.handshakeTimer.unref();
    } else this.markReady();
  }

  handshakeTimedOut(socket) {
    this.handshakeTimer = null;
    if (socket !== this.socket) return;     // already replaced or closed
    this.lastErrorCode = 'handshake timeout';
    socket.destroy();                       // 'close' does the rest: one line, then a reconnect
  }

  markReady() {
    clearTimeout(this.handshakeTimer);
    this.handshakeTimer = null;
    this.ready = true;
    this.attempts = 0;
    if (!this.wasUp) {
      this.wasUp = true;
      this.log(this.downLogged ? 'redis: back online' : 'redis: ready');
      this.downLogged = false;
    }
    this.flush();
  }

  // Writes every command that is not on the wire yet, in the order asked.
  // A command already sent stays at the head of the queue until its reply
  // comes, so the unsent ones behind it are the ones to look for.
  flush() {
    if (!this.ready || !this.socket) return;
    const batch = [];
    for (const entry of this.waiting) {
      if (entry.sent) continue;
      entry.sent = true;
      batch.push(encodeCommand(entry.args));
    }
    if (batch.length > 0) this.socket.write(Buffer.concat(batch));
  }

  onData(chunk) {
    this.buffer = this.buffer.length === 0 ? chunk : Buffer.concat([this.buffer, chunk]);
    if (this.buffer.length > MAX_BUFFER_BYTES) {
      // More unread bytes than any reply here can need: the server is out of
      // step, or sending on purpose. MAX_BULK_BYTES bounds one bulk string;
      // this bounds the whole lot. Same way back as for bytes that are not
      // RESP (the 'close' that follows logs one line and reconnects).
      this.lastErrorCode = 'oversized reply';
      this.socket.destroy();
      return;
    }
    try {
      for (;;) {
        const parsed = parseReply(this.buffer);
        if (!parsed) return;
        this.buffer = this.buffer.subarray(parsed.consumed);
        this.onReply(parsed.reply);
      }
    } catch (err) {
      // Out of step with the server: the only safe way back is a new connection.
      this.lastErrorCode = err.message;
      if (this.socket) this.socket.destroy();
    }
  }

  onReply(reply) {
    if (this.handshakeLeft > 0) {
      this.handshakeLeft -= 1;
      if (reply instanceof Error) return this.handshakeFailed(reply);
      if (this.handshakeLeft === 0) this.markReady();
      return;
    }
    const entry = this.waiting.shift();
    if (!entry) throw new Error('redis sent a reply nobody is waiting for');
    clearTimeout(entry.timer);
    if (reply instanceof Error) entry.reject(reply);
    else entry.resolve(reply);
  }

  handshakeFailed(err) {
    // A wrong password or database does not heal on this socket. Fail every
    // waiting command now instead of one timeout at a time. The message
    // (WRONGPASS ..., ERR DB index is out of range) carries no secret.
    this.handshakeLeft = 0;
    this.rejectWaiting(err, () => true);
    this.reportDown(err.message);
    this.socket.destroy();
  }

  onClosed() {
    this.socket = null;
    this.ready = false;
    this.buffer = Buffer.alloc(0);
    this.handshakeLeft = 0;
    clearTimeout(this.handshakeTimer);
    this.handshakeTimer = null;
    // Replies to commands already on the wire can never arrive: fail them.
    // Commands that were never sent stay queued for the next connection.
    this.rejectWaiting(new Error('redis connection lost'), (entry) => entry.sent);
    if (this.closed) return;
    this.reportDown(this.lastErrorCode || 'closed by the server');
    // Back off 100 ms, 200 ms, 400 ms, ... up to 2 s between attempts.
    const delay = Math.min(100 * 2 ** this.attempts, 2000);
    this.attempts += 1;
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      if (!this.closed) this.connect();
    }, delay);
    this.reconnectTimer.unref();
  }

  expire(entry) {
    const index = this.waiting.indexOf(entry);
    if (index === -1) return;             // already answered
    this.waiting.splice(index, 1);
    entry.reject(new Error('redis timeout'));
    if (entry.sent && this.socket) {
      // The server stopped answering. A late reply would be credited to the
      // next command, so start over with a fresh connection instead.
      this.lastErrorCode = 'timeout';
      this.socket.destroy();
    }
  }

  rejectWaiting(err, shouldReject) {
    this.waiting = this.waiting.filter((entry) => {
      if (!shouldReject(entry)) return true;
      clearTimeout(entry.timer);
      entry.reject(err);
      return false;
    });
  }

  // One line when things go wrong, one when they recover: a Redis that stays
  // down for an hour must not fill the journal.
  reportDown(reason) {
    if (this.wasUp) {
      this.wasUp = false;
      this.log(`redis: connection lost (${reason}); reconnecting`);
    } else if (!this.downLogged) {
      this.log(`redis: not available (${reason}); retrying`);
    }
    this.downLogged = true;               // the next successful connect says "back online"
  }

  close() {
    this.closed = true;
    clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    clearTimeout(this.handshakeTimer);
    this.handshakeTimer = null;
    this.rejectWaiting(new Error('redis client closed'), () => true);
    const socket = this.socket;
    this.socket = null;                   // first, so its 'close' event is ignored
    if (socket) socket.destroy();
  }
}

// DEEPFLUX_REDIS_URL like redis://:password@127.0.0.1:6381/0
//   → { host, port, username, password, db }, or null when unset or unusable.
// Null rather than an exception: a bad value must not stop the runner, since
// every command then simply fails and the functions answer their own fallbacks.
function parseRedisUrl(raw) {
  if (!raw) return null;
  let url;
  try { url = new URL(raw); } catch (err) { return null; }   // err.input would expose the password
  if (url.protocol !== 'redis:') return null;                 // plain TCP only: no TLS in this client
  const decode = (part) => {
    try { return decodeURIComponent(part); } catch (err) { return null; }
  };
  const username = decode(url.username);
  const password = decode(url.password);
  const port = Number(url.port || 6379);
  const dbPart = url.pathname.replace(/^\//, '');
  const db = dbPart === '' ? 0 : /^\d+$/.test(dbPart) ? Number(dbPart) : null;
  if (username === null || password === null || db === null) return null;
  if (!url.hostname || !Number.isInteger(port) || port < 1 || port > 65535) return null;
  return { host: url.hostname.replace(/^\[|\]$/g, ''), port, username, password, db };
}

// ------------------------------------------------------------ Upstash adapter
//
// The functions POST `[[cmd, arg, ...], ...]` to
// `<UPSTASH_REDIS_REST_URL>/pipeline` and read `[{ result }, ...]`. This
// adapter answers exactly that origin from the local Redis and lets every
// other URL through to the real fetch, which is why the function files did not
// need a single change.

// Everything the functions store lives under df: — df:online, df:dl:<file>,
// df:room:<id> — with letters, digits and "._:-" in the ids (room.js strips
// every other character before building its key). A command on any other key
// never reaches Redis.
const KEY_PATTERN = /^df:[A-Za-z0-9_.:-]{1,200}$/;

// download.js increments a counter for every file name that passes its own
// pattern, and those keys never expire. Anyone can make names up, so on a
// small Redis that never evicts they would fill its memory for good, after
// which rooms and downloads fail on every write. Only the total is ever read
// back (stats.js), so the per-file counters get a fixed number of distinct
// names. df:dl:total is not one of them: never counted, never capped.
const MAX_DOWNLOAD_COUNTERS = 64;
const DOWNLOAD_COUNTER_KEY = /^df:dl:(?!total$).+/;

// How many arguments each command takes and how many of them are keys. These
// are the shapes the four functions use; anything else is refused.
//   keys: 'all' means every argument is a key (DEL key [key ...]).
//   pairs: ZADD key score member [score member ...] takes arguments in twos.
//   options: SET's trailing options are checked separately, below.
const COMMANDS = {
  INCR: { minArgs: 1, maxArgs: 1, keys: 1 },
  ZADD: { minArgs: 3, maxArgs: Infinity, keys: 1, pairs: true },
  ZREM: { minArgs: 2, maxArgs: Infinity, keys: 1 },
  ZREMRANGEBYSCORE: { minArgs: 3, maxArgs: 3, keys: 1 },
  ZCARD: { minArgs: 1, maxArgs: 1, keys: 1 },
  GET: { minArgs: 1, maxArgs: 1, keys: 1 },
  SET: { minArgs: 4, maxArgs: 5, keys: 1, options: true },
  DEL: { minArgs: 1, maxArgs: Infinity, keys: 'all' },
};

// The request body as the functions send it (JSON like [["incr","df:dl:total"]])
//   → an array of Redis commands: the upper-case verb plus string arguments.
// Throws on anything that is not one of the known shapes.
function parsePipeline(text) {
  let list;
  try { list = JSON.parse(text); } catch (err) { throw new Error('invalid pipeline'); }
  if (!Array.isArray(list) || list.length > MAX_PIPELINE_COMMANDS) throw new Error('invalid pipeline');
  return list.map(parseCommand);
}

function parseCommand(raw) {
  if (!Array.isArray(raw) || raw.length === 0 || typeof raw[0] !== 'string') throw new Error('invalid pipeline');
  const name = raw[0].toUpperCase();             // the functions send lower-case verbs
  // hasOwn, not `COMMANDS[name]`: "__PROTO__", "CONSTRUCTOR" and the like
  // would otherwise pick up inherited members and skip every check below.
  const rule = Object.hasOwn(COMMANDS, name) ? COMMANDS[name] : null;
  if (!rule) throw new Error('invalid pipeline');
  const args = raw.slice(1).map(argumentToString);
  if (args.length < rule.minArgs || args.length > rule.maxArgs) throw new Error('invalid pipeline');
  if (rule.pairs && args.length % 2 === 0) throw new Error('invalid pipeline');
  if (rule.options && !validSetOptions(args)) throw new Error('invalid pipeline');
  const keyCount = rule.keys === 'all' ? args.length : rule.keys;
  for (let i = 0; i < keyCount; i++) {
    if (!KEY_PATTERN.test(args[i])) throw new Error('invalid pipeline');
  }
  return [name, ...args];
}

// Scores, TTLs and timestamps arrive as numbers; everything else as strings.
function argumentToString(arg) {
  if (typeof arg === 'string') return arg;
  if (typeof arg === 'number' && Number.isFinite(arg)) return String(arg);
  throw new Error('invalid pipeline');
}

// SET key value EX seconds [NX] — the two forms room.js sends. The expiry is
// required, not optional: a SET without one would store a key for good in a
// Redis that is small and never evicts. No other option (KEEPTTL, GET, XX,
// a second EX, ...) can be sent through here.
function validSetOptions(args) {
  if (String(args[2]).toUpperCase() !== 'EX') return false;
  if (!/^[1-9]\d{0,8}$/.test(String(args[3]))) return false;
  return args.length === 4 || (args.length === 5 && String(args[4]).toUpperCase() === 'NX');
}

function requestUrl(input) {
  const raw = typeof input === 'string' ? input : input && typeof input.url === 'string' ? input.url : String(input);
  try { return new URL(raw); } catch (err) { return null; }
}

// The value of a header, whichever of fetch's three header shapes was used.
function headerValue(headers, name) {
  if (!headers) return undefined;
  if (typeof headers.get === 'function') return headers.get(name);
  if (Array.isArray(headers)) {
    const pair = headers.find(([key]) => String(key).toLowerCase() === name);
    return pair ? pair[1] : undefined;
  }
  const key = Object.keys(headers).find((candidate) => candidate.toLowerCase() === name);
  return key === undefined ? undefined : headers[key];
}

// The functions send the body as a string in `init`. A string or bytes is
// read; anything else (a stream, form data) returns null: not a pipeline.
// A body that lives on a Request object is a stream, so it is not read.
function bodyText(body) {
  if (body === undefined || body === null) return '';
  if (typeof body === 'string') return body;
  if (body instanceof Uint8Array) return Buffer.from(body.buffer, body.byteOffset, body.byteLength).toString('utf8');
  if (body instanceof ArrayBuffer) return Buffer.from(body).toString('utf8');
  return null;
}

// Comparing digests of equal length makes the comparison take the same time
// wherever the two strings differ, so a wrong token cannot be found byte by byte.
function secretEquals(a, b) {
  const digest = (text) => crypto.createHash('sha256').update(text, 'utf8').digest();
  return crypto.timingSafeEqual(digest(a), digest(b));
}

// The per-file download counters this process has let through, as the verdict
// on one more command: true when it may go to Redis. An INCR on a name not
// seen before costs one of the `max`; every other command costs nothing.
// There is one adapter per process, which makes this a limit per process: a
// restart starts over, with 64 new names.
function createCounterBudget(max = MAX_DOWNLOAD_COUNTERS) {
  const names = new Set();
  return (command) => {
    if (command[0] !== 'INCR' || !DOWNLOAD_COUNTER_KEY.test(command[1])) return true;
    if (names.has(command[1])) return true;
    if (names.size >= max) return false;
    names.add(command[1]);
    return true;
  };
}

async function answerPipeline(url, input, init, redis, token, allows) {
  const json = (status, payload) => new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
  // As fetch itself does: `init` wins, and what it leaves out comes from a
  // Request object, when there is one.
  const headers = (init && init.headers) || (input && input.headers);
  const auth = headerValue(headers, 'authorization');
  if (!token || typeof auth !== 'string' || !secretEquals(auth, `Bearer ${token}`)) {
    return json(401, { error: 'unauthorized' });
  }
  const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
  const text = init ? bodyText(init.body) : input && input.body ? null : '';
  if (url.pathname !== '/pipeline' || method !== 'POST' || text === null) {
    return json(400, { error: 'invalid pipeline' });
  }
  let commands;
  try { commands = parsePipeline(text); } catch (err) { return json(400, { error: 'invalid pipeline' }); }
  // All commands go out together and Redis runs them in order on this one
  // connection: like Upstash's pipeline, and just as little atomic. A command
  // that fails is reported in its own slot, so the others still count. The
  // same slot is where a per-file download counter past its budget is
  // refused: download.js takes no notice of the answer and redirects anyway.
  const slots = await Promise.all(commands.map((command) => {
    if (!allows(command)) return { error: 'download counter cap' };
    return redis.send(command).then((result) => ({ result }), (err) => ({ error: err.message }));
  }));
  return json(200, slots);
}

// Builds the replacement for globalThis.fetch. Returns null when `baseUrl` is
// empty or not a URL: nothing is wrapped then.
function createFetchAdapter({ redis, baseUrl, token }) {
  if (!baseUrl) return null;
  let origin;
  try { origin = new URL(baseUrl).origin; } catch (err) { return null; }
  const realFetch = globalThis.fetch;
  const allows = createCounterBudget();
  const adapter = async function fetchAdapter(input, init) {
    const url = requestUrl(input);
    if (!url || url.origin !== origin) return realFetch.call(this, input, init);
    return answerPipeline(url, input, init, redis, token, allows);
  };
  return {
    install() { globalThis.fetch = adapter; },
    restore() { if (globalThis.fetch === adapter) globalThis.fetch = realFetch; },
  };
}

// The adapter answers only UPSTASH_REDIS_REST_URL, but the functions fall back
// to KV_REST_API_URL (the Vercel Marketplace names). With only that pair set
// nothing would be wrapped, and every command would go to the real Upstash
// over the internet instead of the Redis on this machine. That is the one
// environment in which "nothing is wrapped" is not safe, so it is refused:
// one line, naming the variables and never their values.
function refuseUnwrapped(env) {
  if (!env.KV_REST_API_URL && !env.KV_REST_API_TOKEN) return;
  throw new Error('KV_REST_API_URL or KV_REST_API_TOKEN is set and UPSTASH_REDIS_REST_URL is unset or not a URL: the runner would not wrap fetch, and the functions, which accept those names too, would send to the real Upstash instead of the Redis on this machine. Set UPSTASH_REDIS_REST_URL as the README says, or unset KV_REST_API_URL and KV_REST_API_TOKEN.');
}

// Installs the adapter for a running runner, reading the environment the way
// the functions do (so the adapter accepts exactly the token they send).
// Returns null — nothing wrapped — when UPSTASH_REDIS_REST_URL is unset or not
// a URL: the functions then answer "not configured" themselves and never call
// fetch. Unless KV_REST_API_URL or KV_REST_API_TOKEN is set in that case:
// then it throws instead (see refuseUnwrapped). The returned object's
// restore() puts the real fetch back.
function installFetchAdapter(redis, settings) {
  const baseUrl = process.env.UPSTASH_REDIS_REST_URL || '';
  if (!baseUrl) {
    refuseUnwrapped(process.env);
    settings.log('UPSTASH_REDIS_REST_URL is not set: the functions will answer "not configured"');
    return null;
  }
  // The same pin the functions apply. Failing it is the operator's call, but
  // it means every pipeline will be refused, so say so once.
  let pinned = false;
  try {
    const url = new URL(baseUrl);
    pinned = url.protocol === 'https:' && url.hostname.endsWith('.upstash.io');
  } catch (err) {
    refuseUnwrapped(process.env);
    settings.log('UPSTASH_REDIS_REST_URL is not a URL: fetch is not wrapped');
    return null;
  }
  if (!pinned) {
    settings.log('UPSTASH_REDIS_REST_URL is not an https://*.upstash.io address; the functions will answer "not configured"');
  }
  const token = process.env.UPSTASH_REDIS_REST_TOKEN || process.env.KV_REST_API_TOKEN || '';
  const wrapped = createFetchAdapter({ redis, baseUrl, token });
  wrapped.install();
  // Redis only matters once the adapter is on: without it no command is ever sent.
  if (!redis.config) settings.log('DEEPFLUX_REDIS_URL is unset or not a redis:// URL; every Redis command will fail');
  // Without a token the functions see no credentials, so nothing is counted
  // and nothing on the site would say why: the zeros would just appear.
  if (!token) settings.log('no UPSTASH_REDIS_REST_TOKEN and no KV_REST_API_TOKEN: the functions will answer "not configured", and any pipeline would be answered 401');
  return wrapped;
}

// --------------------------------------------------------------- HTTP layer

class PayloadTooLargeError extends Error {
  constructor() {
    super('payload too large');
    this.code = 'PAYLOAD_TOO_LARGE';
  }
}

class ClientDisconnectedError extends Error {
  constructor() {
    super('client disconnected');
    this.code = 'CLIENT_DISCONNECTED';
  }
}

// The request body as raw UTF-8 text, at most `limit` bytes. Rejects with
// PayloadTooLargeError past the limit and ClientDisconnectedError when the
// client goes away, in which case there is nobody left to answer.
function readBody(req, limit) {
  return new Promise((resolve, reject) => {
    if (Number(req.headers['content-length']) > limit) {
      reject(new PayloadTooLargeError());       // known too large from the header: read nothing
      return;
    }
    const chunks = [];
    let size = 0;
    let settled = false;
    const finish = (err, text) => {
      if (settled) return;
      settled = true;
      req.removeListener('data', onData);
      req.removeListener('end', onEnd);
      req.removeListener('error', onError);
      req.removeListener('aborted', onAborted);
      if (err) reject(err);
      else resolve(text);
    };
    const onData = (chunk) => {
      size += chunk.length;
      if (size > limit) {
        req.pause();
        finish(new PayloadTooLargeError());
        return;
      }
      chunks.push(chunk);
    };
    const onEnd = () => finish(null, Buffer.concat(chunks).toString('utf8'));
    const onError = () => finish(new ClientDisconnectedError());
    const onAborted = () => finish(new ClientDisconnectedError());
    req.on('data', onData);
    req.on('end', onEnd);
    req.on('error', onError);
    req.on('aborted', onAborted);
  });
}

// A request that announced a body nobody will read: a path that is no
// function is answered before its body arrives. Measured on the VM
// (2026-12-27): answered at once, and then the connection stayed open with
// the body unfinished - more than 100 s, for Node's requestTimeout does not
// apply once the response has been sent. Such a connection cannot be reused
// anyway, so the answer says it ends here, and Node closes it with the
// answer: the same mechanism as for a body cut off at the timeout.
function announcesUnreadBody(req) {
  return Number(req.headers['content-length']) > 0 || req.headers['transfer-encoding'] !== undefined;
}

function notFound(req, res) {
  res.statusCode = 404;
  res.setHeader('Content-Type', 'text/plain; charset=utf-8');
  if (announcesUnreadBody(req)) res.setHeader('Connection', 'close');
  res.end('not found');
}

function replyTooLarge(res) {
  // The rest of the body is left unread, so this connection cannot be reused.
  res.statusCode = 413;
  res.setHeader('Content-Type', 'text/plain; charset=utf-8');
  res.setHeader('Connection', 'close');
  res.end('payload too large');
}

function setDefaultContentType(res, value) {
  if (!res.hasHeader('Content-Type')) res.setHeader('Content-Type', value);
}

// Adds the four methods the functions use to the native response. Everything
// else (setHeader, end, statusCode, writeHead) stays Node's own.
function decorateRes(res) {
  res.status = function status(code) {
    res.statusCode = code;
    return res;
  };
  res.send = function send(body) {
    if (res.writableEnded) return res;      // a second answer would throw inside Node
    if (typeof body === 'string') setDefaultContentType(res, 'text/html; charset=utf-8');
    else if (body instanceof Uint8Array) setDefaultContentType(res, 'application/octet-stream');
    else {
      setDefaultContentType(res, 'application/json; charset=utf-8');
      body = JSON.stringify(body);
    }
    res.end(body);
    return res;
  };
  res.json = function json(obj) {
    if (res.writableEnded) return res;
    setDefaultContentType(res, 'application/json; charset=utf-8');
    res.end(JSON.stringify(obj));
    return res;
  };
  res.redirect = function redirect(code, location) {
    if (typeof code !== 'number') { location = code; code = 302; }
    if (res.writableEnded) return res;
    res.statusCode = code;
    res.setHeader('Location', location);
    res.end();
    return res;
  };
}

// A function that threw, rejected, or did not answer in time. One line only:
// the method, the path and the status. Never the body, a token, or what a
// room stores.
function fail(ctx, why) {
  if (ctx.done) return;
  ctx.done = true;
  clearTimeout(ctx.timer);
  const { req, res, pathname, settings } = ctx;
  if (res.headersSent || res.destroyed) {
    res.destroy();                          // a half-written response is beyond repair
  } else {
    res.statusCode = 500;
    res.setHeader('Content-Type', 'application/json');
    // Cut off while the body was still coming in: the rest of it is left
    // unread, so this connection cannot be reused (as with an oversized body).
    if (!req.readableEnded) res.setHeader('Connection', 'close');
    res.end('{"error":"internal"}');
  }
  settings.log(`${req.method} ${pathname} ${res.statusCode} (${why})`);
}

async function serveApi(ctx, fn) {
  const { req, res, url, settings } = ctx;
  // The clock starts before the body is read, not after it. A client that
  // sends the headers and then trickles or withholds its body must be cut
  // off after functionTimeoutMs like any other slow call; before, it was
  // bounded only by Node's own requestTimeout, and each such request parked
  // a socket and its buffers for minutes.
  ctx.timer = setTimeout(() => fail(ctx, 'timeout'), settings.functionTimeoutMs);
  // Once the response is closed (answered, client gone, socket shut at stop)
  // there is nothing left that a timeout could still rescue.
  res.once('close', () => clearTimeout(ctx.timer));
  let body;
  try {
    body = await readBody(req, BODY_LIMIT_BYTES);
  } catch (err) {
    clearTimeout(ctx.timer);                // no function will run for this request
    // The timeout may have answered while the body was arriving. The client
    // then has its 500 already (or is gone), and no 413 follows it.
    if (!ctx.done && err.code === 'PAYLOAD_TOO_LARGE') replyTooLarge(res);
    return;
  }
  // Timed out while the body was coming in: the client already has its 500.
  // The function must not run now, or a heartbeat would still land in Redis
  // for a request that was answered as failed.
  if (ctx.done) return;

  // The function sees a Vercel-style request: a prototype chain over the native
  // request object gives it req.query and req.body. HEAD shows up as GET
  // without touching the native object, which Node needs as it is to strip the
  // body from the answer.
  const vreq = Object.create(req);
  vreq.query = Object.fromEntries(url.searchParams);
  vreq.body = body;
  if (req.method === 'HEAD') vreq.method = 'GET';
  decorateRes(res);

  try {
    await fn(vreq, res);
  } catch (err) {
    return fail(ctx, 'error');
  } finally {
    // Keep the timer when the function returned without answering: the 500
    // must still come.
    if (res.writableEnded) clearTimeout(ctx.timer);
  }
}

function route(req, res, functions, settings) {
  let url;
  try { url = new URL(req.url, 'http://localhost'); } catch (err) { return notFound(req, res); }
  const pathname = url.pathname;
  const name = pathname.startsWith(API_PREFIX) ? pathname.slice(API_PREFIX.length) : '';
  // hasOwn, not `functions[name]`: "/api/constructor" must not find a function.
  if (!Object.hasOwn(functions, name)) return notFound(req, res);
  // The api/ folder is only ever loaded with require(); nothing under /api/
  // that is not one of the four names is served, as a function or as a file.
  const ctx = { req, res, url, pathname, settings, done: false, timer: null };
  serveApi(ctx, functions[name]).catch(() => fail(ctx, 'error'));
}

// Loads the four function modules once. require() caches, so this is also the
// only time the files are read. A missing or broken file stops the start,
// instead of failing on every request later.
function loadFunctions(apiDir = API_DIR) {
  const functions = {};
  for (const name of FUNCTION_NAMES) {
    const fn = require(path.join(apiDir, `${name}.js`));
    if (typeof fn !== 'function') throw new Error(`${name}.js does not export a function`);
    functions[name] = fn;
  }
  return functions;
}

// Starts the runner. Production reads the environment; options are for tests.
//   host:              the only accepted value is 127.0.0.1
//   port:              default process.env.PORT, else 8787 (0 = a free port)
//   functionTimeoutMs: default process.env.DEEPFLUX_FUNCTION_TIMEOUT_MS, else 15000
//   redisTimeoutMs:    default process.env.DEEPFLUX_REDIS_TIMEOUT_MS, else 3000
//   shutdownGraceMs:   default 5000 (no environment variable: only tests shorten it)
//   functions:         { download, heartbeat, room, stats } instead of ../api
//   log:               gets one-line messages (default: stdout, with a timestamp)
// Resolves with { port, url, server, redis, settings, stop }.
async function start(options = {}) {
  const host = options.host === undefined ? HOST : options.host;
  if (host !== HOST) throw new Error(`refusing to listen on ${host}: this runner is loopback-only`);
  const pick = (option, envName, fallback) => {
    if (option !== undefined) return option;
    return envNumber(process.env, envName, fallback);
  };
  const settings = {
    port: options.port !== undefined ? options.port : envNumber(process.env, 'PORT', DEFAULT_PORT, 65535),
    functionTimeoutMs: pick(options.functionTimeoutMs, 'DEEPFLUX_FUNCTION_TIMEOUT_MS', DEFAULT_FUNCTION_TIMEOUT_MS),
    redisTimeoutMs: pick(options.redisTimeoutMs, 'DEEPFLUX_REDIS_TIMEOUT_MS', DEFAULT_REDIS_TIMEOUT_MS),
    shutdownGraceMs: options.shutdownGraceMs === undefined ? DEFAULT_SHUTDOWN_GRACE_MS : options.shutdownGraceMs,
    log: options.log || log,
  };
  const functions = options.functions || loadFunctions();
  const redis = new RedisClient(parseRedisUrl(process.env.DEEPFLUX_REDIS_URL), {
    timeoutMs: settings.redisTimeoutMs,
    log: settings.log,
  });

  const server = http.createServer((req, res) => route(req, res, functions, settings));
  // Caddy keeps idle backend connections for minutes. If Node closed an idle
  // socket first, a request reusing it at that very moment would fail, so this
  // server stays idle far longer than Caddy does.
  server.keepAliveTimeout = 125 * 1000;
  server.headersTimeout = 130 * 1000;
  // Node's own limit for receiving one whole request (300 s by default). On
  // the four API paths the function timeout cuts a slow body at 15 s; this is
  // the net under it, for headers that stall before there is anything to
  // answer. It starts with the first byte of a request, so an idle keep-alive
  // connection is not touched (that is keepAliveTimeout above). It does NOT
  // end a connection the runner has answered already: measured on the VM
  // (2026-12-27), a 404 answered at once left its connection open until the
  // idle timeout, 126 s. That is why a path that is no function closes the
  // connection itself when a body was announced (notFound).
  server.requestTimeout = 30000;

  // Before the first request can arrive: the functions look fetch up globally
  // when they call it. It may also refuse the environment (see inside), so it
  // runs before anything is open: a refused start leaves nothing behind.
  const adapter = installFetchAdapter(redis, settings);
  if (redis.config) redis.connect();         // a warm connection, and a wrong password shows at boot

  try {
    await new Promise((resolve, reject) => {
      server.once('error', reject);
      server.listen(settings.port, HOST, () => {
        server.removeListener('error', reject);
        resolve();
      });
    });
  } catch (err) {
    if (adapter) adapter.restore();
    redis.close();
    throw err;
  }
  const port = server.address().port;

  // Graceful stop: stop taking requests, let in-flight ones finish, and end
  // within shutdownGraceMs whatever is still running.
  let stopping = null;
  const stop = () => {
    if (stopping) return stopping;
    stopping = new Promise((resolve) => {
      if (adapter) adapter.restore();
      server.close(() => {                   // called once every connection is gone
        redis.close();
        resolve();
      });
      // Idle keep-alive sockets would otherwise hold server.close() open until
      // they time out on their own.
      if (server.closeIdleConnections) server.closeIdleConnections();
      const forceTimer = setTimeout(() => {
        if (server.closeAllConnections) server.closeAllConnections();
      }, settings.shutdownGraceMs);
      forceTimer.unref();
    });
    return stopping;
  };

  // An error on the server itself, not on a request (those are answered or
  // logged per request), has no listener once the one from listen() is gone.
  // An unlistened 'error' event is an uncaught exception: the process would
  // die at once. Stopping ends in the same place under Restart=always, and
  // more gently: in-flight requests finish, and the exit status is 0.
  server.on('error', (err) => {
    settings.log(`server error (${err.message}); stopping`);
    stop();
  });

  return { port, url: `http://${HOST}:${port}`, server, redis, settings, stop };
}

if (require.main === module) {
  start()
    .then((app) => {
      app.settings.log(`listening on ${app.url}`);
      let stopping = false;
      const shutdown = () => {
        // A second signal means "now": stop waiting for in-flight requests.
        if (stopping) process.exit(0);
        stopping = true;
        app.stop().then(() => process.exit(0));
      };
      process.once('SIGTERM', shutdown);
      process.once('SIGINT', shutdown);
    })
    .catch((err) => {
      // The message alone: it names a missing file or a busy port, nothing secret.
      console.error(`${new Date().toISOString()} could not start: ${err.message}`);
      process.exit(1);
    });
}

module.exports = {
  start,
  loadFunctions,
  RedisClient,
  parseRedisUrl,
  parseReply,
  encodeCommand,
  parsePipeline,
  createFetchAdapter,
  installFetchAdapter,
  envNumber,
};
