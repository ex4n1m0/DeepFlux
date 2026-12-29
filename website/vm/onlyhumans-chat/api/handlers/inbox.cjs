var __defProp = Object.defineProperty;
var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
var __getOwnPropNames = Object.getOwnPropertyNames;
var __hasOwnProp = Object.prototype.hasOwnProperty;
var __export = (target, all) => {
  for (var name in all)
    __defProp(target, name, { get: all[name], enumerable: true });
};
var __copyProps = (to, from, except, desc) => {
  if (from && typeof from === "object" || typeof from === "function") {
    for (let key of __getOwnPropNames(from))
      if (!__hasOwnProp.call(to, key) && key !== except)
        __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
  }
  return to;
};
var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

// ../OnlyHumans-main/api/inbox.ts
var inbox_exports = {};
__export(inbox_exports, {
  default: () => handler
});
module.exports = __toCommonJS(inbox_exports);

// ../OnlyHumans-main/api/_mail-crypto.ts
var import_node_crypto = require("node:crypto");
function ed25519Verify(sig, msg, rawPub) {
  const spki = Buffer.alloc(44);
  const prefix = Buffer.from("302a300506032b6570032100", "hex");
  prefix.copy(spki, 0);
  Buffer.from(rawPub).copy(spki, 12);
  try {
    const key = (0, import_node_crypto.createPublicKey)({ key: spki, format: "der", type: "spki" });
    return (0, import_node_crypto.verify)(null, msg, key, sig);
  } catch {
    return false;
  }
}
function libp2pEd25519Key(buf) {
  let i = 0;
  let type = -1;
  let data = null;
  while (i < buf.length) {
    const tag = buf[i++];
    const fieldNum = tag >> 3;
    const wireType = tag & 7;
    if (wireType === 0) {
      let v = 0;
      let sh = 0;
      for (; ; ) {
        const b = buf[i++];
        v |= (b & 127) << sh;
        sh += 7;
        if (!(b & 128)) break;
      }
      if (fieldNum === 1) type = v;
    } else if (wireType === 2) {
      let len = 0;
      let sh = 0;
      for (; ; ) {
        const b = buf[i++];
        len |= (b & 127) << sh;
        sh += 7;
        if (!(b & 128)) break;
      }
      const val = buf.subarray(i, i + len);
      i += len;
      if (fieldNum === 2) data = val;
    } else {
      return null;
    }
  }
  if (type !== 1 || !data || data.length !== 32) return null;
  return data;
}
function b64decode(s) {
  const ALPHA = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
  const vals = [];
  for (const c of s) {
    const idx = ALPHA.indexOf(c);
    if (idx < 0) throw new Error("bad b64 char");
    vals.push(idx);
  }
  const out = [];
  for (let j = 0; j < vals.length; j += 4) {
    const c = vals.slice(j, j + 4);
    let n = 0;
    for (let k = 0; k < c.length; k++) n |= c[k] << 18 - 6 * k;
    out.push(n >> 16 & 255);
    if (c.length > 2) out.push(n >> 8 & 255);
    if (c.length > 3) out.push(n & 255);
  }
  return new Uint8Array(out);
}
function mailCanonical(from, to, ts, envJson) {
  return new TextEncoder().encode(`OH1-mail-v1|${from}|${to}|${ts}|${envJson}`);
}
var B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
function peerIdFromLibp2pKey(pubProtobuf) {
  const mh = new Uint8Array(2 + pubProtobuf.length);
  mh[0] = 0;
  mh[1] = pubProtobuf.length;
  mh.set(pubProtobuf, 2);
  let n = 0n;
  for (const b of mh) n = n * 256n + BigInt(b);
  let out = "";
  while (n > 0n) {
    out = B58_ALPHABET[Number(n % 58n)] + out;
    n /= 58n;
  }
  for (const b of mh) {
    if (b !== 0) break;
    out = "1" + out;
  }
  return out;
}

// ../OnlyHumans-main/api/_hub-store.ts
var STORE_VARIABLES = [
  ["HUB_STORE_URL", "HUB_STORE_TOKEN", "body"],
  ["UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "path"]
];
var URL_SHAPE = /^https:\/\/[^\s/?#]+(:\d{1,5})?(\/[^\s]*)?$/;
var LOOPBACK_URL_SHAPE = /^http:\/\/(127\.0\.0\.1|\[::1\])(:\d{1,5})?(\/[^\s]*)?$/;
var TOKEN_SHAPE = /^[\x21-\x7e]{16,512}$/;
var STORE_TIMEOUT_MS = 5e3;
function hubStoreEnv(env = process.env) {
  for (const [urlName, tokenName, form] of STORE_VARIABLES) {
    const url = env[urlName];
    const token = env[tokenName];
    if (!url && !token) continue;
    if (!url || !token) continue;
    if (!(URL_SHAPE.test(url) || LOOPBACK_URL_SHAPE.test(url)) || !TOKEN_SHAPE.test(token)) return null;
    return { url: url.replace(/\/$/, ""), token, form };
  }
  return null;
}
var StoreError = class extends Error {
  /** The HTTP status the store answered when it refused the request — 0 when
   *  there is no such answer. */
  status;
  /** Whether the STORE said so — it refused the request, or named a command
   *  that failed. Not so when its answer never came in time, or is not shaped
   *  as one: then what it did with the commands is not known. */
  answered;
  constructor(message, status = 0, answered = true) {
    super(message);
    this.status = status;
    this.answered = answered;
  }
};
function storeRefused(e) {
  const status = e instanceof StoreError ? e.status : 0;
  return status >= 400 && status < 500;
}
function storeFailed(e) {
  const status = e instanceof StoreError ? e.status : 0;
  return status >= 500;
}
function isDeadline(e) {
  const name = e?.name;
  return name === "TimeoutError" || name === "AbortError";
}
function failureDetail(e) {
  if (e instanceof StoreError) return e.message;
  if (e instanceof SyntaxError) return "a stored record is not JSON";
  return isDeadline(e) ? "the store did not answer in time" : "the store did not answer";
}
var headers = (store) => ({ Authorization: `Bearer ${store.token}` });
var deadline = () => AbortSignal.timeout(STORE_TIMEOUT_MS);
async function refused(what, r) {
  let text = "";
  try {
    text = (await r.text()).slice(0, 300);
  } catch {
    text = "";
  }
  throw new StoreError(`store ${what} ${r.status}: ${text}`, r.status);
}
function failedCommand(commands, answers) {
  for (const [i, element] of answers.entries()) {
    if (element !== null && typeof element === "object" && "error" in element) {
      const name = Array.isArray(commands[i]) ? String(commands[i][0]) : "?";
      const why = String(element.error).slice(0, 200);
      return new StoreError(`store pipe: ${name} failed: ${why}`);
    }
  }
  return null;
}
async function pipeAnswers(store, commands) {
  const sent = commands.map((command) => Array.isArray(command) ? command.map(String) : command);
  const r = await fetch(`${store.url}/pipeline`, {
    method: "POST",
    headers: { ...headers(store), "Content-Type": "application/json" },
    body: JSON.stringify(sent),
    signal: deadline()
  });
  if (!r.ok) await refused("pipe", r);
  let j;
  try {
    j = await r.json();
  } catch (e) {
    throw new StoreError(isDeadline(e) ? "store pipe: its answer did not arrive in time" : "store pipe: an answer that is not JSON", 0, false);
  }
  if (!Array.isArray(j) || j.length !== sent.length) {
    throw new StoreError(`store pipe: an answer with ${Array.isArray(j) ? j.length : "no"} result(s) for ${sent.length} command(s)`, 0, false);
  }
  return j;
}
async function hubPipe(store, commands) {
  const answers = await pipeAnswers(store, commands);
  const failed = failedCommand(commands, answers);
  if (failed) throw failed;
  return answers;
}
async function hubPipeReported(store, commands) {
  return pipeAnswers(store, commands);
}

// ../OnlyHumans-main/api/inbox.ts
var HOUR_MS = 36e5;
var WINDOW_HOURS = 24;
var LETTER_COST = 128;
var BOX_COST = 1024;
var PUSH_COST = 512;
var LIFE_GRACE_SECONDS = 10;
var LIFE_MIN_SECONDS = 30;
var CLOSED_KEY = "rl:mailclosed";
var CLOSED_SECONDS = 20;
var HELD_SECONDS = 600;
function byteBudget(name, fallback) {
  const raw = process.env[name]?.trim() ?? "";
  return /^\d{1,15}$/.test(raw) && Number(raw) > 0 ? Number(raw) : fallback;
}
async function handler(req, res) {
  if (req.method !== "PUT" && req.method !== "POST") {
    res.status(405).json({ error: "method not allowed" });
    return;
  }
  const store = hubStoreEnv();
  if (!store) {
    res.status(503).json({ error: "hub storage not configured" });
    return;
  }
  const items = req.body?.items ?? [];
  if (!Array.isArray(items) || items.length === 0 || items.length > 16) {
    res.status(400).json({ error: "items must be 1..16" });
    return;
  }
  for (const it of items) {
    if (typeof it?.to !== "string" || it.to.length < 8 || it.to.length > 128 || typeof it?.from !== "string" || it.from.length < 8 || it.from.length > 128 || typeof it?.public_key_b64 !== "string" || it.public_key_b64.length > 256 || typeof it?.env_json !== "string" || it.env_json.length > 65536 || typeof it?.ts_ms !== "number" || typeof it?.sig_b64 !== "string" || it.sig_b64.length > 128) {
      res.status(400).json({ error: "bad item shape" });
      return;
    }
  }
  const sender = items[0].from;
  if (items.some((it) => it.from !== sender)) {
    res.status(400).json({ error: "one sender per request" });
    return;
  }
  const now = Date.now();
  if (items.some((it) => Math.abs(now - it.ts_ms) > 25 * 36e5)) {
    res.status(400).json({ error: "stale item" });
    return;
  }
  for (const it of items) {
    let ok = false;
    try {
      const pub = b64decode(it.public_key_b64);
      const raw = libp2pEd25519Key(pub);
      const sig = b64decode(it.sig_b64);
      if (raw && sig.length === 64 && peerIdFromLibp2pKey(pub) === it.from) {
        ok = ed25519Verify(sig, mailCanonical(it.from, it.to, it.ts_ms, it.env_json), raw);
      }
    } catch {
      ok = false;
    }
    if (!ok) {
      res.status(403).json({ error: "signature verification failed (key does not derive sender)" });
      return;
    }
  }
  try {
    const lines = items.map((it) => JSON.stringify(it));
    const boxes = [...new Set(items.map((it) => it.to))];
    const charge = PUSH_COST + BOX_COST * boxes.length + lines.reduce((sum, line) => sum + Buffer.byteLength(line, "utf8") + LETTER_COST, 0);
    const hour = Math.floor(now / HOUR_MS);
    const throttle = `rl:mail:${sender}`;
    const senderCounter = `rl:mailb:${sender}:${hour}`;
    const hubCounter = `rl:mailh:${hour}`;
    const perHour = byteBudget("MAIL_SENDER_BYTES_PER_HOUR", 4 * 1024 * 1024);
    const perWindow = byteBudget("MAIL_TOTAL_BYTES_PER_DAY", 32 * 1024 * 1024);
    const uncharge = () => hubPipe(store, [
      ["incrby", senderCounter, String(-charge)],
      ["expire", senderCounter, "7200"],
      ["incrby", hubCounter, String(-charge)],
      ["expire", hubCounter, String((WINDOW_HOURS + 1) * 3600)]
    ]);
    const later = () => res.status(429).json({ error: "rate limited" });
    const admit = await hubPipe(store, [["set", throttle, "1", "EX", "4", "NX"], ["get", CLOSED_KEY]]);
    const closed = admit[1]?.result;
    if (admit[0]?.result !== "OK" || closed !== null && closed !== void 0) {
      later();
      return;
    }
    const ask = [["get", senderCounter]];
    const windowAt = ask.length;
    for (let h = hour; h > hour - WINDOW_HOURS; h -= 1) ask.push(["get", `rl:mailh:${h}`]);
    const lifeAt = ask.length;
    for (const to of boxes) ask.push(["get", `rl:inboxlife:${to}`]);
    const read = await hubPipe(store, ask);
    const counter = (i) => {
      const v = read[i]?.result;
      if (v === null || v === void 0) return 0;
      if (typeof v === "number") return Number.isFinite(v) ? Math.max(0, v) : Number.NaN;
      return typeof v === "string" && /^-?\d{1,16}$/.test(v) ? Math.max(0, Number(v)) : Number.NaN;
    };
    const senderBytes = counter(0);
    let windowBytes = 0;
    let known = Number.isFinite(senderBytes);
    for (let i = 0; i < WINDOW_HOURS; i += 1) {
      const v = counter(windowAt + i);
      if (Number.isFinite(v)) windowBytes += v;
      else known = false;
    }
    if (!known) {
      later();
      return;
    }
    if (senderBytes + charge > perHour) {
      await hubPipe(store, [["expire", throttle, String(HELD_SECONDS)]]).catch(() => {
      });
      later();
      return;
    }
    if (windowBytes + charge > perWindow) {
      await hubPipe(store, [["set", CLOSED_KEY, "1", "EX", String(CLOSED_SECONDS)]]).catch(() => {
      });
      later();
      return;
    }
    const at = Date.now();
    const life = boxes.map((_, i) => {
      const v = read[lifeAt + i]?.result;
      const fresh = { fresh: true, death: at + WINDOW_HOURS * HOUR_MS, seconds: WINDOW_HOURS * 3600 };
      if (v === null || v === void 0) return fresh;
      if (typeof v !== "string" || !/^\d{1,16}$/.test(v)) return { fresh: false, death: 0, seconds: 0 };
      const left = Number(v) - at;
      return left <= 0 ? fresh : { fresh: false, death: Number(v), seconds: Math.floor(left / 1e3) };
    });
    if (life.some((l) => !l.fresh && l.seconds < LIFE_MIN_SECONDS)) {
      later();
      return;
    }
    const paid = await hubPipe(store, [
      ["incrby", senderCounter, String(charge)],
      ["expire", senderCounter, "7200"],
      ["incrby", hubCounter, String(charge)],
      ["expire", hubCounter, String((WINDOW_HOURS + 1) * 3600)]
    ]);
    const counted = (v) => typeof v === "number" && Number.isFinite(v) ? v : Number.NaN;
    const beforeThisHour = windowBytes - counter(windowAt);
    if (!(counted(paid[0]?.result) <= perHour && counted(paid[2]?.result) + beforeThisHour <= perWindow)) {
      await uncharge().catch(() => {
      });
      later();
      return;
    }
    const pipe = [];
    boxes.forEach((to, i) => {
      const mine = items.filter((it) => it.to === to);
      pipe.push(
        life[i].fresh ? ["set", `rl:inboxlife:${to}`, String(life[i].death), "EX", String(WINDOW_HOURS * 3600 + LIFE_GRACE_SECONDS)] : ["set", `rl:inboxlife:${to}`, String(life[i].death), "EX", String(life[i].seconds + LIFE_GRACE_SECONDS), "NX"]
      );
      for (const it of mine) pipe.push(["rpush", `inbox:${to}`, lines[items.indexOf(it)]]);
      pipe.push(["expire", `inbox:${to}`, String(life[i].seconds)]);
      pipe.push(["ltrim", `inbox:${to}`, "-32", "-1"]);
    });
    let answers;
    try {
      answers = await hubPipeReported(store, pipe);
    } catch (e) {
      if (storeFailed(e)) {
        await hubPipe(store, boxes.map((to, i) => ["expire", `inbox:${to}`, String(life[i].seconds)])).catch(() => {
        });
      }
      if (storeRefused(e)) await uncharge().catch(() => {
      });
      throw e;
    }
    const failed = failedCommand(pipe, answers);
    if (failed) {
      const aLetterStored = answers.some((a, i) => pipe[i][0] === "rpush" && !(a !== null && typeof a === "object" && "error" in a));
      if (!aLetterStored) await uncharge().catch(() => {
      });
      throw failed;
    }
    res.status(200).json({ ok: true, stored: items.length });
  } catch (e) {
    res.status(500).json({ error: "redis failed", detail: failureDetail(e) });
  }
}
