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

// ../OnlyHumans-main/api/room/[roomId].ts
var roomId_exports = {};
__export(roomId_exports, {
  default: () => handler
});
module.exports = __toCommonJS(roomId_exports);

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

// ../OnlyHumans-main/api/room/[roomId].ts
async function handler(req, res) {
  if (req.method !== "GET") {
    res.status(405).json({ error: "method not allowed" });
    return;
  }
  const { roomId } = req.query;
  const store = hubStoreEnv();
  if (!store || typeof roomId !== "string" || !/^[0-9a-f]{32}$/.test(roomId)) {
    res.status(400).json({ error: "bad request" });
    return;
  }
  try {
    const raw = await hubGet(store, `room:${roomId}`);
    if (raw === null) {
      res.status(404).json({ error: "no host record" });
      return;
    }
    res.status(200).json(JSON.parse(raw));
  } catch (e) {
    res.status(500).json({ error: "redis failed", detail: failureDetail(e) });
  }
}
