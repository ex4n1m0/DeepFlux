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

// ../OnlyHumans-main/api/inbox/[peerId].ts
var peerId_exports = {};
__export(peerId_exports, {
  default: () => handler
});
module.exports = __toCommonJS(peerId_exports);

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
function drainCanonical(peer, ts) {
  return new TextEncoder().encode(`OH1-drain-v1|${peer}|${ts}`);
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

// ../OnlyHumans-main/api/inbox/[peerId].ts
async function handler(req, res) {
  if (req.method !== "GET") {
    res.status(405).json({ error: "method not allowed" });
    return;
  }
  const store = hubStoreEnv();
  if (!store) {
    res.status(503).json({ error: "hub storage not configured" });
    return;
  }
  const peerId = Array.isArray(req.query.peerId) ? req.query.peerId[0] : req.query.peerId;
  const ts = Number(req.query.ts_ms);
  const sigB64 = req.query.sig_b64;
  if (typeof peerId !== "string" || peerId.length < 8 || peerId.length > 128 || !Number.isFinite(ts) || typeof sigB64 !== "string") {
    res.status(400).json({ error: "bad request" });
    return;
  }
  if (Math.abs(Date.now() - ts) > 6e4) {
    res.status(400).json({ error: "stale timestamp" });
    return;
  }
  try {
    const registered = await hubGet(store, `peer:${peerId}`);
    const pubB64 = registered ? JSON.parse(registered).public_key_b64 : void 0;
    let ok = false;
    try {
      const pubRaw = pubB64 ? libp2pEd25519Key(b64decode(pubB64)) : null;
      const sig = b64decode(String(sigB64));
      if (pubRaw && sig.length === 64) {
        ok = ed25519Verify(sig, drainCanonical(peerId, ts), pubRaw);
      }
    } catch {
      ok = false;
    }
    if (!ok) {
      res.status(403).json({ error: "drain not authorized" });
      return;
    }
    await hubPipe(store, [["del", `rl:inboxlife:${peerId}`]]).catch(() => {
    });
    const box = `inbox:${peerId}`;
    const out = store.form === "body" ? await hubPipe(store, [["lmpop", "1", box, "LEFT", "COUNT", "32"]]) : await hubPipe(store, [["lrange", box, "0", "-1"], ["del", box]]);
    const popped = out[0]?.result;
    const raw = store.form === "body" ? Array.isArray(popped) && Array.isArray(popped[1]) ? popped[1] : [] : Array.isArray(popped) ? popped : [];
    const items = raw.map((s) => {
      try {
        return JSON.parse(s);
      } catch {
        return null;
      }
    }).filter(Boolean);
    res.setHeader("Cache-Control", "no-store");
    res.status(200).json({ items });
  } catch (e) {
    res.status(500).json({ error: "redis failed", detail: failureDetail(e) });
  }
}
