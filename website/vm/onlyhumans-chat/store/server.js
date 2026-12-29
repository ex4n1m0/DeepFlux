'use strict';

/*
 * hub-store — where Deeparzak's chat mailbox lives.
 *
 * The account server (apps/tracker) keeps the chat mailbox — peer records,
 * room hosts, inboxes, presence — in a store its hub routes reach over HTTPS.
 * Until 2026-12-27 that was a Redis hosted by Upstash, on a free allowance
 * of 500,000 commands a month that ran out before the month did. This
 * service holds the same data in a Redis that listens on this machine only,
 * on the owner's own VM behind the existing Caddy, and speaks just enough of
 * the REST protocol the hub routes already use that the account server's
 * store class needed only its two variables — and, for this service, a body
 * in place of the URL for its two long commands (see the API below).
 *
 * Held-to rules for this file (as for services/deeparzak-relay):
 *   - Node built-in modules only, no packages, no build step, plain
 *     CommonJS, targeting the Node 20 standard library.
 *   - The only Redis commands that pass are the ones the hub routes use, and
 *     only on keys under the namespaces this instance serves — `dm1:` by
 *     default, the hub's namespace (ADR-013 D4). A stolen bearer token reaches
 *     this mailbox and nothing else: no other key, no configuration, no
 *     script, no flush.
 *   - Nothing is logged but event names, command names, status codes and
 *     counts: never the token, never a key, never a stored value. The values
 *     are the peers' sealed envelopes and signed records; they stay opaque
 *     here as they did at Upstash.
 *
 * WHO IT SERVES. Deeparzak's account server writes under `dm1:`, the default.
 * The OnlyHumans website's hub (onlyhumans.deepflux.space) ran out of the same
 * Upstash allowance the same day, and runs this same program as a second
 * instance — its own port, token and Redis — serving the website's own keys
 * (HUB_STORE_KEY_PREFIXES, see README.md).
 *
 * HTTP API — the subset of the Upstash REST protocol that lib/hub-store.ts
 * of the account server uses (see README.md for the deployment):
 *   GET|POST /<command>/<arg>/<arg>...[?ARG=value&FLAG]
 *                          one command: the path segments, then the query
 *                          parameters, are its arguments, in order. Upstash's
 *                          own form, kept for the account server's fallback.
 *   POST /<command>        body: the arguments as a JSON array of strings —
 *                          the form the account server uses with this
 *                          service, since a long registration makes a long
 *                          URL, and a body is read only after the token is
 *                          checked.
 *   POST /pipeline         body: an array of commands, each an array of
 *                          strings. They run in order and are answered in
 *                          order; a command that fails gets an {error} of
 *                          its own and the rest still run.
 *   GET /healthz           this service and its Redis; no token needed.
 *   Everything else needs `Authorization: Bearer <token>` (401 without).
 */

const http = require('node:http');
const net = require('node:net');
const { timingSafeEqual } = require('node:crypto');

/** The namespace the account server's hub routes write to (ADR-013 D4), and
 *  the only one this service served until the website's hub joined it. */
const KEY_PREFIX = 'dm1:';
/** How many namespaces one instance may serve, and how long each may be. */
const MAX_KEY_PREFIXES = 32;
const MAX_KEY_PREFIX_CHARS = 64;
/** Keys are `dm1:peer:<id>` and the like; the ids are bounded by the hub's schemas. */
const MAX_KEY_CHARS = 512;
/** `SCAN … COUNT n` asks Redis for about n keys a page. A page is bounded, so
 *  the website's presence route — the one caller — cannot make Redis walk a
 *  whole keyspace in one go. */
const MAX_SCAN_COUNT = 1000;
/** One stored value is a signed record or a sealed envelope, at most about 200 KB. */
const MAX_ARG_BYTES = 1024 * 1024;
/** The account server's inbox batch caps at 2 MiB and the website's at about 3 MiB; this never refuses what either sends. */
const DEFAULT_MAX_BODY_BYTES = 4 * 1024 * 1024;
const DEFAULT_MAX_PIPELINE = 256;
const MAX_BULK_BYTES = 16 * 1024 * 1024;
const MAX_ARRAY_ITEMS = 65536;
const CRLF = Buffer.from('\r\n', 'latin1');

/**
 * The commands the hub routes use, each with the position of its key among
 * its arguments and the argument counts it is allowed. `lmpop` is the
 * one-command drain the account server moves to; Redis 7 has it, the VM's
 * Redis 6 does not, so it is made here from a transaction of two commands.
 * `scan` names no key (key -1): its MATCH pattern carries the namespace, and
 * `check` holds it to one namespace at a time. The website's presence route
 * uses it to count live rooms; the account server does not use it at all.
 * `incrby` keeps the website's mail budgets — bytes pushed per sender and
 * hour, and per day for the whole hub — in counters under `rl:`.
 */
const COMMANDS = {
  get: { key: 0, min: 1, max: 1 },
  scan: { key: -1, min: 2, max: 5 },
  set: { key: 0, min: 2, max: 8 },
  del: { key: 0, min: 1, max: 1 },
  expire: { key: 0, min: 2, max: 2 },
  incrby: { key: 0, min: 2, max: 2 },
  rpush: { key: 0, min: 2, max: 34 },
  ltrim: { key: 0, min: 3, max: 3 },
  lrange: { key: 0, min: 3, max: 3 },
  lpop: { key: 0, min: 1, max: 2 },
  lmpop: { key: 1, min: 2, max: 6 },
  zadd: { key: 0, min: 3, max: 129 },
  zrem: { key: 0, min: 2, max: 2 },
  zremrangebyscore: { key: 0, min: 3, max: 3 },
  zcard: { key: 0, min: 1, max: 1 },
};

/** A request that breaks this API's rules: refused with 400, never retried. */
class Refused extends Error {
  constructor(message) {
    super(message);
    this.name = 'Refused';
  }
}

/** This service cannot answer just now (its Redis is away or silent): 503. */
class StoreDown extends Error {
  constructor(message) {
    super(message);
    this.name = 'StoreDown';
  }
}

/** Redis answered a command with an error (WRONGTYPE, a bad number, ...). */
class RedisCommandError extends Error {
  constructor(message) {
    super(message);
    this.name = 'RedisCommandError';
  }
}

// ---------------------------------------------------------------------------
// The Redis wire format (RESP2), enough to send commands and read replies.

/** One command as Redis receives it: an array of bulk strings. */
function encodeCommand(args) {
  const parts = [Buffer.from(`*${args.length}\r\n`, 'latin1')];
  for (const arg of args) {
    const bytes = Buffer.from(arg, 'utf8');
    parts.push(Buffer.from(`$${bytes.length}\r\n`, 'latin1'), bytes, CRLF);
  }
  return Buffer.concat(parts);
}

/** Reads whole replies out of the bytes as they arrive; a reply is {t, v}:
 *  t '+' simple string, '-' error, ':' integer, '$' bulk (string or null),
 *  '*' array (an array of replies, or null). */
class RespReader {
  constructor() {
    this.buf = Buffer.alloc(0);
  }

  push(chunk) {
    this.buf = this.buf.length === 0 ? chunk : Buffer.concat([this.buf, chunk]);
  }

  /** The next whole reply, or undefined when the bytes so far do not hold one.
   *  Throws on a reply this reader cannot make sense of. */
  read() {
    const parsed = this._at(0);
    if (parsed === null) return undefined;
    this.buf = this.buf.subarray(parsed.next);
    return parsed.reply;
  }

  _at(from) {
    const buf = this.buf;
    if (from >= buf.length) return null;
    const type = String.fromCharCode(buf[from]);
    const eol = buf.indexOf(CRLF, from + 1);
    if (eol === -1) return null;
    const line = buf.toString('latin1', from + 1, eol);
    const simple = { '+': true, '-': true, ':': true };
    if (simple[type]) {
      if (type === ':') {
        if (!/^-?\d{1,17}$/.test(line)) throw new Error('bad integer reply');
        return { reply: { t: ':', v: Number(line) }, next: eol + 2 };
      }
      return { reply: { t: type, v: line }, next: eol + 2 };
    }
    if (!/^-?\d{1,15}$/.test(line)) throw new Error('bad length reply');
    const length = Number(line);
    if (length < -1) throw new Error('bad length reply');
    if (type === '$') {
      if (length === -1) return { reply: { t: '$', v: null }, next: eol + 2 };
      if (length > MAX_BULK_BYTES) throw new Error('oversized bulk reply');
      const end = eol + 2 + length + 2;
      if (buf.length < end) return null;
      if (buf[end - 2] !== 13 || buf[end - 1] !== 10) throw new Error('unterminated bulk reply');
      return { reply: { t: '$', v: buf.toString('utf8', eol + 2, eol + 2 + length) }, next: end };
    }
    if (type === '*') {
      if (length === -1) return { reply: { t: '*', v: null }, next: eol + 2 };
      if (length > MAX_ARRAY_ITEMS) throw new Error('oversized array reply');
      const items = [];
      let at = eol + 2;
      for (let i = 0; i < length; i += 1) {
        const item = this._at(at);
        if (item === null) return null;
        items.push(item.reply);
        at = item.next;
      }
      return { reply: { t: '*', v: items }, next: at };
    }
    throw new Error('unknown reply type');
  }
}

// ---------------------------------------------------------------------------
// One connection to a Redis on this machine.

/** `redis://[:password@]host[:port][/db]`, as `ioredis` and the CLI write it. */
function parseRedisUrl(url) {
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    throw new Error('the Redis address is not a URL');
  }
  if (parsed.protocol !== 'redis:') throw new Error('the Redis address must start with redis://');
  const password = parsed.password === '' ? null : decodeURIComponent(parsed.password);
  const db = parsed.pathname === '' || parsed.pathname === '/' ? 0 : Number(parsed.pathname.slice(1));
  if (!Number.isInteger(db) || db < 0) throw new Error('the Redis address has no valid database number');
  return { host: parsed.hostname, port: Number(parsed.port || 6379), password, db };
}

/**
 * A client for one Redis. Every command — and every whole transaction — takes
 * the connection alone, in the order asked, so nothing of two requests can
 * interleave. Nothing waits for a Redis that is away: while the connection is
 * down a command fails at once, and the client reconnects on its own.
 */
class RedisClient {
  constructor({ host, port, password = null, db = 0, connectTimeoutMs = 5000, commandTimeoutMs = 3000, log = () => {} }) {
    this.host = host;
    this.port = port;
    this.password = password;
    this.db = db;
    this.connectTimeoutMs = connectTimeoutMs;
    this.commandTimeoutMs = commandTimeoutMs;
    this.log = log;
    /** True while the hub's commands may be sent: connected, and signed in when a password is set. */
    this.ready = false;
    /** True while the socket is up — the sign-in itself is sent on it before `ready`. */
    this._up = false;
    this._socket = null;
    this._reader = new RespReader();
    this._pending = [];
    this._tail = Promise.resolve();
    this._retryTimer = null;
    this._backoffMs = 250;
    this._closed = false;
    this._connect();
  }

  /** Run one command; a reply Redis sends as an error is thrown. */
  async call(args) {
    const reply = await this._alone(() => this._send(args));
    if (reply.t === '-') throw new RedisCommandError(reply.v);
    return reply;
  }

  /** Run commands as one transaction (MULTI … EXEC); the replies come back
   *  as an array, in order, and empty if Redis refused the whole transaction. */
  async transaction(commands) {
    const reply = await this._alone(() => this._transaction(commands));
    if (reply.t === '-') throw new RedisCommandError(reply.v);
    return reply;
  }

  close() {
    this._closed = true;
    clearTimeout(this._retryTimer);
    if (this._socket) this._socket.destroy();
    this._failPending();
  }

  _alone(fn) {
    const run = this._tail.then(fn, fn);
    this._tail = run.then(
      () => {},
      () => {},
    );
    return run;
  }

  async _transaction(commands) {
    await this._send(['multi']);
    try {
      for (const command of commands) await this._send(command);
      return await this._send(['exec']);
    } catch (err) {
      // A command Redis could not queue breaks the transaction; a lost
      // connection ends it by itself. Leave the connection usable either way.
      if (this.ready) await this._send(['discard']).catch(() => {});
      throw err;
    }
  }

  /** Write one command and wait for its reply. Only the sign-in itself is
   *  sent before `ready`: anything else that arrives meanwhile is refused at
   *  once, so no command of the hub ever runs unsigned, or on another
   *  database than the one asked for. */
  _send(args, handshake = false) {
    if (this._closed || !this._up || (!handshake && !this.ready)) {
      return Promise.reject(new StoreDown('the store is not reachable'));
    }
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => this._lost(new StoreDown('the store did not answer in time')), this.commandTimeoutMs);
      this._pending.push({ resolve, reject, timer });
      this._socket.write(encodeCommand(args));
    });
  }

  _connect() {
    if (this._closed) return;
    clearTimeout(this._retryTimer);
    const socket = net.createConnection({ host: this.host, port: this.port });
    this._socket = socket;
    this._up = false;
    this.ready = false;
    this._reader = new RespReader();
    this._pending = [];
    const connectTimer = setTimeout(() => socket.destroy(), this.connectTimeoutMs);
    socket.setNoDelay(true);
    socket.setKeepAlive(true, 30000);

    socket.on('connect', async () => {
      clearTimeout(connectTimer);
      this._up = true;
      if (this.password !== null) {
        let signedIn;
        try {
          signedIn = await this._send(['auth', this.password], true);
        } catch {
          return; // the connection went before the answer; 'close' reconnects
        }
        if (signedIn.t !== '+') {
          this.log('redis: refused the password (the setting and the Redis do not agree)');
          socket.destroy();
          return;
        }
      }
      if (this.db !== 0) {
        let selected;
        try {
          selected = await this._send(['select', String(this.db)], true);
        } catch {
          return;
        }
        if (selected.t !== '+') {
          this.log('redis: refused the database number');
          socket.destroy();
          return;
        }
      }
      if (this._socket === socket && !this._closed) {
        this.ready = true;
        this._backoffMs = 250;
        this.log('redis: connected');
      }
    });

    socket.on('data', (chunk) => {
      this._reader.push(chunk);
      try {
        for (;;) {
          const reply = this._reader.read();
          if (reply === undefined) break;
          const pending = this._pending.shift();
          if (pending === undefined) throw new Error('a reply nobody asked for');
          clearTimeout(pending.timer);
          pending.resolve(reply);
        }
      } catch (err) {
        this._lost(err);
      }
    });

    socket.on('error', () => {
      // Refused, reset, timed out: 'close' follows and does the work.
    });

    socket.on('close', () => {
      clearTimeout(connectTimer);
      if (this._socket !== socket) return;
      this._socket = null;
      this._up = false;
      this.ready = false;
      this._failPending();
      if (!this._closed) this._scheduleReconnect();
    });
  }

  /** The connection can no longer be trusted (a reply that makes no sense, a
   *  command that stayed unanswered): drop it and everything waiting on it. */
  _lost(reason) {
    if (this._socket) this._socket.destroy(reason);
  }

  _failPending() {
    const pending = this._pending;
    this._pending = [];
    for (const p of pending) {
      clearTimeout(p.timer);
      p.reject(new StoreDown('the store connection was lost'));
    }
  }

  _scheduleReconnect() {
    const delay = this._backoffMs;
    this._backoffMs = Math.min(this._backoffMs * 2, 5000);
    this._retryTimer = setTimeout(() => this._connect(), delay);
  }
}

// ---------------------------------------------------------------------------
// The HTTP face.

/** A reply as the account server reads it: the value, arrays of values, null. */
function valueOf(reply) {
  switch (reply.t) {
    case '+':
    case ':':
    case '$':
      return reply.v;
    case '*':
      return reply.v === null ? null : reply.v.map(valueOf);
    case '-':
      throw new RedisCommandError(reply.v);
    default:
      throw new Error('unknown reply');
  }
}

function decodePiece(text) {
  try {
    return decodeURIComponent(text);
  } catch {
    throw new Refused('malformed percent-encoding');
  }
}

/** Query parameters become arguments in their order: `EX=300` is two, a bare `NX` is one. */
function queryArguments(query) {
  const out = [];
  for (const pair of query.split('&')) {
    if (pair === '') continue;
    const eq = pair.indexOf('=');
    if (eq === -1) out.push(decodePiece(pair));
    else out.push(decodePiece(pair.slice(0, eq)), decodePiece(pair.slice(eq + 1)));
  }
  return out;
}

function readBody(req, maxBytes) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    let done = false;
    let over = false;
    const tooBig = () => {
      const err = new Refused('the body is larger than this service takes');
      err.tooBig = true;
      return err;
    };
    const finish = (fn, value) => {
      if (done) return;
      done = true;
      fn(value);
    };
    req.on('data', (chunk) => {
      size += chunk.length;
      if (over) return;
      if (size > maxBytes) {
        // Past the cap nothing more is kept — but the rest is still read, so
        // the caller gets its 413 rather than a connection reset (a socket
        // closed with unread bytes in it resets). Not for ever, though: four
        // times the cap, and the answer goes out while the rest is coming.
        over = true;
        chunks.length = 0;
        if (size > maxBytes * 4) finish(reject, tooBig());
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (over) finish(reject, tooBig());
      else finish(resolve, Buffer.concat(chunks).toString('utf8'));
    });
    req.on('error', () => finish(reject, new Refused('the request ended before its body was whole')));
    req.on('aborted', () => finish(reject, over ? tooBig() : new Refused('the body was not sent whole')));
  });
}

/** `LMPOP 1 <key> [LEFT] [COUNT n]`, as the account server's drain sends it:
 *  the first n items off the left of the list, removed, as [key, items] — or
 *  null when the list is empty or absent (what LMPOP answers). */
function lmpopTransaction(args) {
  if (args[0] !== '1') throw new Refused('lmpop: one list at a time is served here');
  const rest = args.slice(2);
  let count = 1;
  let i = 0;
  if (rest[i] === 'LEFT') i += 1;
  if (rest[i] === 'RIGHT') throw new Refused('lmpop: only the left end of a list is served here');
  if (i < rest.length) {
    if (rest[i] !== 'COUNT' || i + 1 >= rest.length) throw new Refused('lmpop: expected COUNT <n>');
    count = Number(rest[i + 1]);
    i += 2;
  }
  if (i !== rest.length || !Number.isInteger(count) || count < 1 || count > 64) {
    throw new Refused('lmpop: expected LMPOP 1 <key> [LEFT] [COUNT <1..64>]');
  }
  const key = args[1];
  return { key, commands: [['lrange', key, '0', String(count - 1)], ['ltrim', key, String(count), '-1']] };
}

/**
 * A prefix is printable ASCII without a blank, a comma, a quote or a glob's
 * metacharacters (`* ? [ ] \`), up to MAX_KEY_PREFIX_CHARS long. The glob
 * characters are out because `scan` builds its pattern from a prefix
 * (`<prefix>*`): a `*` inside a prefix would let a scan list the whole
 * database while every other command still refused the same keys.
 */
const PREFIX_SHAPE = new RegExp(`^[\\x21\\x23-\\x26\\x28\\x29\\x2b\\x2d-\\x3e\\x40-\\x5a\\x5e-\\x7e]{1,${MAX_KEY_PREFIX_CHARS}}$`);

/**
 * The namespaces an instance serves, from HUB_STORE_KEY_PREFIXES (prefixes
 * separated by commas): the account server's alone when the variable is not
 * set, or null when what it holds cannot be namespaces (see PREFIX_SHAPE; no
 * two alike, at most MAX_KEY_PREFIXES).
 */
function parseKeyPrefixes(text) {
  if (text === undefined || text.trim() === '') return [KEY_PREFIX];
  const prefixes = [];
  for (const piece of text.split(',')) {
    const prefix = piece.trim();
    if (!PREFIX_SHAPE.test(prefix) || prefixes.includes(prefix)) return null;
    prefixes.push(prefix);
  }
  return prefixes.length === 0 || prefixes.length > MAX_KEY_PREFIXES ? null : prefixes;
}

/**
 * Make the check of one command against COMMANDS for one set of namespaces;
 * it returns how to run the command. Every command but `scan` names its key
 * (rule.key), `scan` has none — its MATCH pattern carries the namespace.
 */
function makeCommandPlanner(keyPrefixes) {
  const namespaces = keyPrefixes.map((prefix) => `"${prefix}"`).join(' or ');
  const inside = (text) => keyPrefixes.some((prefix) => text.startsWith(prefix));
  /** `SCAN <cursor> [MATCH <pattern>] [COUNT <n>]`. The pattern must be one
   *  whole namespace (`room:*`), so a scan lists one hub's keys and nothing
   *  else; without a MATCH it would walk the entire database. */
  const checkScan = (args) => {
    if (!/^\d{1,20}$/.test(args[0])) throw new Refused('scan: the cursor must be a number');
    let pattern = null;
    for (let i = 1; i < args.length; i += 2) {
      const word = args[i].toLowerCase();
      const value = args[i + 1];
      if (value === undefined) throw new Refused('scan: expected MATCH <pattern> or COUNT <n>');
      if (word === 'match') {
        pattern = value;
      } else if (word === 'count') {
        if (!/^\d{1,7}$/.test(value) || Number(value) < 1 || Number(value) > MAX_SCAN_COUNT) {
          throw new Refused(`scan: COUNT must be a number from 1 to ${MAX_SCAN_COUNT}`);
        }
      } else {
        throw new Refused('scan: expected MATCH <pattern> or COUNT <n>');
      }
    }
    if (pattern === null) throw new Refused('scan: a MATCH pattern is required here');
    if (!keyPrefixes.some((prefix) => pattern === `${prefix}*`)) {
      throw new Refused(`scan: the pattern must be one namespace followed by "*" (${namespaces})`);
    }
  };
  const checks = { scan: checkScan };

  return function planCommand(command, args) {
    // Looked up as a property the table owns: `COMMANDS["constructor"]` would
    // otherwise answer with a function, not a rule.
    const rule = Object.hasOwn(COMMANDS, command) ? COMMANDS[command] : undefined;
    if (rule === undefined) throw new Refused(`unsupported command "${command}"`);
    if (args.length < rule.min || args.length > rule.max) {
      throw new Refused(`wrong number of arguments for "${command}"`);
    }
    let bytes = 0;
    for (const arg of args) {
      bytes += Buffer.byteLength(arg, 'utf8');
      if (bytes > MAX_ARG_BYTES) throw new Refused('an argument is longer than this service takes');
    }
    if (rule.key >= 0) {
      const key = args[rule.key];
      if (!inside(key) || key.length > MAX_KEY_CHARS) {
        throw new Refused(`keys start with ${namespaces} here`);
      }
    }
    // What a command must satisfy beyond its key: so far only `scan`.
    if (Object.hasOwn(checks, command)) checks[command](args);
    return rule === COMMANDS.lmpop ? lmpopTransaction(args) : null;
  };
}

/**
 * The service, as an unlistened `http.Server` over a Redis client.
 *  - `redis`: a RedisClient, or anything with the same `call(args)`,
 *    `transaction(commands)` and `ready`.
 *  - `token`: the bearer token every request but /healthz must carry.
 *  - `keyPrefixes`: the namespaces served; `dm1:` alone unless told otherwise.
 */
function createHubStoreServer({
  redis,
  token,
  log = () => {},
  maxBodyBytes = DEFAULT_MAX_BODY_BYTES,
  maxPipeline = DEFAULT_MAX_PIPELINE,
  keyPrefixes = [KEY_PREFIX],
}) {
  if (typeof token !== 'string' || token.length < 16) throw new Error('the token must be a string of at least 16 characters');
  const given = Array.isArray(keyPrefixes) && keyPrefixes.length > 0 && keyPrefixes.every((prefix) => typeof prefix === 'string');
  const namespaces = given ? parseKeyPrefixes(keyPrefixes.join(',')) : null;
  if (namespaces === null) throw new Error('keyPrefixes must be an array of distinct key prefixes');
  const planCommand = makeCommandPlanner(namespaces);
  const expected = Buffer.from(token, 'utf8');

  const send = (res, status, body, extraHeaders = {}) => {
    if (res.headersSent) return;
    const payload = JSON.stringify(body);
    res.writeHead(status, {
      'content-type': 'application/json',
      'cache-control': 'no-store',
      'content-length': Buffer.byteLength(payload),
      ...extraHeaders,
    });
    res.end(payload);
  };

  const carriesToken = (req) => {
    const header = req.headers.authorization;
    if (typeof header !== 'string' || !header.startsWith('Bearer ')) return false;
    const given = Buffer.from(header.slice('Bearer '.length), 'utf8');
    return given.length === expected.length && timingSafeEqual(given, expected);
  };

  const runCommand = async (command, rawArgs) => {
    const args = rawArgs.map(String);
    const special = planCommand(command, args);
    if (special === null) return valueOf(await redis.call([command, ...args]));
    const replies = await redis.transaction(special.commands);
    const items = replies.v === null ? [] : valueOf(replies.v[0]);
    return items.length === 0 ? null : [special.key, items];
  };

  // Refusals are logged at most this often per kind, so a client that keeps
  // sending bad requests cannot fill the journal.
  const lastLogged = new Map();
  const note = (kind, message) => {
    const now = Date.now();
    if (now - (lastLogged.get(kind) ?? 0) < 10000) return;
    lastLogged.set(kind, now);
    log(message);
  };

  const handlePathCommand = async (req, res, pathSegments, query) => {
    const [command, ...rest] = pathSegments;
    let args = [...rest, ...query];
    if (args.length === 0 && req.method === 'POST') {
      // `POST /<command>` with the arguments as a JSON array in the body.
      const text = await readBody(req, maxBodyBytes);
      let body;
      try {
        body = JSON.parse(text);
      } catch {
        throw new Refused('the body is not JSON');
      }
      if (!Array.isArray(body) || body.some((x) => typeof x !== 'string')) {
        throw new Refused('the body must be an array of strings');
      }
      args = body;
    }
    const result = await runCommand(command.toLowerCase(), args);
    send(res, 200, { result });
  };

  const handlePipeline = async (req, res) => {
    const text = await readBody(req, maxBodyBytes);
    let body;
    try {
      body = JSON.parse(text);
    } catch {
      throw new Refused('the body is not JSON');
    }
    if (!Array.isArray(body)) throw new Refused('the body must be an array of commands');
    // One command on its own (`["get", "key"]`) is accepted as a pipeline of one.
    const commands = body.every((x) => typeof x === 'string') ? [body] : body;
    if (commands.length > maxPipeline) throw new Refused('too many commands in one pipeline');
    if (commands.some((c) => !Array.isArray(c) || c.some((x) => typeof x !== 'string'))) {
      throw new Refused('every command must be an array of strings');
    }
    const out = [];
    for (const [command, ...args] of commands) {
      try {
        out.push({ result: await runCommand(String(command).toLowerCase(), args.map(String)) });
      } catch (err) {
        if (err instanceof StoreDown) throw err;
        out.push({ error: err.message });
      }
    }
    send(res, 200, out);
  };

  const handle = async (req, res) => {
    const url = req.url ?? '';
    if (url === '/healthz') {
      if (req.method !== 'GET') {
        send(res, 405, { error: 'method not allowed' });
        return;
      }
      // Asked of the connection's state, not of Redis: this answers anybody,
      // so it must not put a command ahead of the account server's own.
      send(res, redis.ready ? 200 : 503, { ok: redis.ready });
      return;
    }
    if (!carriesToken(req)) {
      // Answered, and the connection closed after the answer: whatever the
      // caller was still sending is discarded unread.
      send(res, 401, { error: 'Unauthorized' }, { connection: 'close' });
      req.resume();
      note('token', 'refused a request without a valid token');
      return;
    }
    if (req.method !== 'GET' && req.method !== 'POST') {
      send(res, 405, { error: 'method not allowed' });
      return;
    }
    const question = url.indexOf('?');
    const path = question === -1 ? url : url.slice(0, question);
    const query = question === -1 ? [] : queryArguments(url.slice(question + 1));
    const segments = path.slice(1).length === 0 ? [] : path.slice(1).split('/').map(decodePiece);
    if (segments.length === 0) {
      send(res, 404, { error: 'not found' });
      return;
    }
    if (segments[0] === 'pipeline' && req.method === 'POST' && segments.length === 1 && query.length === 0) {
      await handlePipeline(req, res);
      return;
    }
    await handlePathCommand(req, res, segments, query);
  };

  const server = http.createServer((req, res) => {
    handle(req, res).catch((err) => {
      if (err instanceof Refused) {
        // An oversized body: the answer goes out, and the connection closes
        // after it — whatever is still arriving is discarded unread.
        if (err.tooBig === true) {
          send(res, 413, { error: err.message }, { connection: 'close' });
          req.resume();
        } else {
          send(res, 400, { error: err.message });
        }
        return;
      }
      if (err instanceof StoreDown) {
        send(res, 503, { error: 'the store is unavailable' });
        note('down', 'answered 503: its Redis is not reachable');
        return;
      }
      if (err instanceof RedisCommandError) {
        send(res, 400, { error: err.message });
        note('redis', `refused a command: ${err.message}`);
        return;
      }
      note('bug', `internal error (${err instanceof Error ? err.name : 'unknown'})`);
      send(res, 500, { error: 'internal error' });
    });
  });
  // Nothing sent before a token is checked may cost much: Node's own 16 KiB
  // limit on a request's head stays, and a body is read only afterwards.
  //
  // Keep-alive: Caddy (see README.md) drops an idle upstream connection
  // after 10 s, this server after 30 s — the proxy always closes first, so a
  // request is never written to a connection this server is about to end.
  // (The head timeout stays above the keep-alive timeout, as Node requires.)
  server.headersTimeout = 35000;
  server.requestTimeout = 60000;
  server.keepAliveTimeout = 30000;
  // The account server keeps a few connections open through Caddy; past this
  // many at once somebody is holding sockets, not using the mailbox.
  server.maxConnections = 1000;

  return {
    server,
    close: () =>
      new Promise((resolve) => {
        server.close(() => resolve());
        server.closeAllConnections();
      }),
  };
}

// ---------------------------------------------------------------------------

const DEFAULT_LISTEN = '127.0.0.1:38117';

const isLoopback = (host) => host === '127.0.0.1' || host === '::1' || host === 'localhost';

/** Read the environment and run. Exits with a message when something needed is absent or unsafe. */
function main() {
  const log = (message) => console.log(`[hub-store] ${message}`);
  const token = process.env.HUB_STORE_TOKEN;
  if (typeof token !== 'string' || token.length < 32) {
    console.error('[hub-store] HUB_STORE_TOKEN must be set, with at least 32 characters');
    process.exit(2);
  }
  const keyPrefixes = parseKeyPrefixes(process.env.HUB_STORE_KEY_PREFIXES);
  if (keyPrefixes === null) {
    console.error('[hub-store] HUB_STORE_KEY_PREFIXES must be key prefixes separated by commas, e.g. "peer:,room:,inbox:"');
    process.exit(2);
  }
  // `127.0.0.1:38117` or `[::1]:38117`.
  const listen = String(process.env.HUB_STORE_LISTEN || DEFAULT_LISTEN);
  const match = /^(.*):(\d{1,5})$/.exec(listen);
  const host = match === null ? '' : match[1].replace(/^\[(.*)\]$/, '$1');
  const port = match === null ? NaN : Number(match[2]);
  if (match === null || !isLoopback(host) || port < 1 || port > 65535) {
    console.error('[hub-store] HUB_STORE_LISTEN must be a loopback address and a port, e.g. 127.0.0.1:38117');
    process.exit(2);
  }
  if (!process.env.REDIS_URL) {
    console.error('[hub-store] REDIS_URL must be set, e.g. redis://:<password>@127.0.0.1:6379');
    process.exit(2);
  }
  let address;
  try {
    address = parseRedisUrl(process.env.REDIS_URL);
  } catch (err) {
    console.error(`[hub-store] REDIS_URL is not usable: ${err instanceof Error ? err.message : 'unknown'}`);
    process.exit(2);
  }
  if (!isLoopback(address.host)) {
    console.error('[hub-store] REDIS_URL must name this machine: the Redis is not to be reached from outside');
    process.exit(2);
  }

  const redis = new RedisClient({ ...address, log });
  const { server, close } = createHubStoreServer({ redis, token, log, keyPrefixes });
  server.on('error', (err) => {
    log(`cannot listen (${err instanceof Error ? err.code || err.message : 'unknown'})`);
    process.exit(1);
  });
  server.listen(port, host, () => log(`listening on ${host}:${port}, ${keyPrefixes.length} namespace(s)`));
  const stop = () => {
    close().then(() => {
      redis.close();
      process.exit(0);
    });
  };
  process.on('SIGINT', stop);
  process.on('SIGTERM', stop);
}

if (require.main === module) main();

module.exports = {
  COMMANDS,
  KEY_PREFIX,
  Refused,
  StoreDown,
  RedisCommandError,
  RespReader,
  RedisClient,
  createHubStoreServer,
  encodeCommand,
  makeCommandPlanner,
  parseKeyPrefixes,
  parseRedisUrl,
};
