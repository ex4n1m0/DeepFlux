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

// ../OnlyHumans-main/api/room.ts
var room_exports = {};
__export(room_exports, {
  default: () => handler
});
module.exports = __toCommonJS(room_exports);
var import_node_crypto = require("node:crypto");

// ../OnlyHumans-main/api/_mail-crypto.ts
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
async function accepted(r, what) {
  let j;
  try {
    j = await r.json();
  } catch (e) {
    throw new StoreError(isDeadline(e) ? `store ${what}: its answer did not arrive in time` : `store ${what}: an answer that is not JSON`, 0, false);
  }
  if (j === null || typeof j !== "object" || Array.isArray(j)) throw new StoreError(`store ${what}: an answer of an unexpected shape`, 0, false);
  return j;
}
async function post(store, command, args) {
  const r = await fetch(`${store.url}/${command}`, {
    method: "POST",
    headers: { ...headers(store), "Content-Type": "application/json" },
    body: JSON.stringify(args),
    signal: deadline()
  });
  if (!r.ok) await refused(command, r);
  return accepted(r, command);
}
async function hubSet(store, key, value, opts) {
  let j;
  if (store.form === "body") {
    j = await post(store, "set", [key, value, "EX", String(opts.ex), ...opts.nx ? ["NX"] : []]);
  } else {
    let u = `${store.url}/set/${encodeURIComponent(key)}/${encodeURIComponent(value)}`;
    const q = [];
    if (opts.ex !== void 0) q.push(`EX=${opts.ex}`);
    if (opts.nx) q.push("NX");
    if (q.length) u += `?${q.join("&")}`;
    const r = await fetch(u, { headers: headers(store), signal: deadline() });
    if (!r.ok) await refused("set", r);
    j = await accepted(r, "set");
  }
  return j.result === "OK" ? "OK" : null;
}
async function hubGet(store, key) {
  let result;
  if (store.form === "body") {
    result = (await post(store, "get", [key])).result;
  } else {
    const r = await fetch(`${store.url}/get/${encodeURIComponent(key)}`, { headers: headers(store), signal: deadline() });
    if (!r.ok) await refused("get", r);
    result = (await accepted(r, "get")).result;
  }
  return typeof result === "string" ? result : null;
}

// ../OnlyHumans-main/api/room.ts
function ed25519Verify(sig, msg, rawPub) {
  const spki = Buffer.alloc(44);
  const prefix = Buffer.from("302a300506032b6570032100", "hex");
  prefix.copy(spki, 0);
  Buffer.from(rawPub).copy(spki, 12);
  try {
    const key = (0, import_node_crypto.createPublicKey)({ key: spki, format: "der", type: "spki" });
    return (0, import_node_crypto.verify)(null, Buffer.from(msg), key, Buffer.from(sig));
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
function canonical(roomId, host, pubB64, ts) {
  const s = `OH1-room|${roomId}|${host}|${pubB64}|${ts}`;
  return new TextEncoder().encode(s);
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
  const {
    room_id: roomId,
    host_peer_id: hostPeerId,
    host_public_key_b64: pubB64,
    ts_ms: ts,
    sig_b64: sigB64
  } = req.body ?? {};
  if (typeof roomId !== "string" || !/^[0-9a-f]{32}$/.test(roomId) || typeof hostPeerId !== "string" || hostPeerId.length > 128 || typeof pubB64 !== "string" || pubB64.length > 256 || typeof ts !== "number") {
    res.status(400).json({ error: "bad payload" });
    return;
  }
  const now = Date.now();
  if (Math.abs(now - ts) > 10 * 6e4) {
    res.status(400).json({ error: "stale timestamp" });
    return;
  }
  let ok = false;
  let derivedHost = null;
  try {
    const pubProto = b64decode(pubB64);
    const pubRaw = libp2pEd25519Key(pubProto);
    const sig = b64decode(sigB64);
    if (pubRaw && sig.length === 64) {
      ok = ed25519Verify(sig, canonical(roomId, hostPeerId, pubB64, ts), pubRaw);
      if (ok) derivedHost = peerIdFromLibp2pKey(pubProto);
    }
  } catch {
    ok = false;
  }
  if (!ok || derivedHost !== hostPeerId) {
    res.status(403).json({ error: "signature verification failed (key does not derive host peer id)" });
    return;
  }
  const record = { room_id: roomId, host_peer_id: hostPeerId, host_public_key_b64: pubB64, ts_ms: ts, sig_b64: sigB64 };
  try {
    const existing = await hubGet(store, `room:${roomId}`);
    let mine = false;
    if (existing !== null) {
      try {
        const cur = JSON.parse(existing);
        mine = cur.host_peer_id === hostPeerId && cur.host_public_key_b64 === pubB64;
      } catch {
        mine = false;
      }
    }
    const won = await hubSet(store, `room:${roomId}`, JSON.stringify(record), { ex: 300, nx: !mine });
    if (!won) {
      const current = existing ?? await hubGet(store, `room:${roomId}`);
      res.status(409).json({ error: "room already hosted", record: current && JSON.parse(current) });
      return;
    }
    res.status(200).json({ ok: true });
  } catch (e) {
    res.status(500).json({ error: "redis failed", detail: failureDetail(e) });
  }
}
