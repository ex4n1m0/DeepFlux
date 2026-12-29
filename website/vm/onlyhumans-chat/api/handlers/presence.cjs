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

// ../OnlyHumans-main/api/presence.ts
var presence_exports = {};
__export(presence_exports, {
  default: () => handler
});
module.exports = __toCommonJS(presence_exports);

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

// ../OnlyHumans-main/api/presence.ts
var ZSET = "presence";
var TTL = 300;
function pruneAndCount(store) {
  const now = Math.floor(Date.now() / 1e3);
  return hubPipe(store, [
    ["zremrangebyscore", ZSET, "-inf", now],
    ["zcard", ZSET]
  ]).then((res) => Number(res[1]?.result ?? 0));
}
var MAX_SCAN_PAGES = 20;
var ROOM_SCAN_BUDGET_MS = 1500;
var scanFailureSaidAt = 0;
async function countLiveRooms(store) {
  let cursor = "0";
  const seen = /* @__PURE__ */ new Set();
  const began = Date.now();
  for (let pageNumber = 0; pageNumber < MAX_SCAN_PAGES; pageNumber += 1) {
    const res = await hubPipe(store, [["scan", cursor, "match", "room:*", "count", 1e3]]);
    const scanned = res[0]?.result;
    if (!Array.isArray(scanned) || !Array.isArray(scanned[1])) {
      throw new Error("store scan: unexpected body");
    }
    cursor = String(scanned[0]);
    for (const k of scanned[1]) seen.add(String(k));
    if (cursor === "0") return seen.size;
    if (Date.now() - began > ROOM_SCAN_BUDGET_MS) break;
  }
  return void 0;
}
async function handler(req, res) {
  const store = hubStoreEnv();
  if (!store) {
    res.status(503).json({ error: "hub storage not configured" });
    return;
  }
  if (req.method === "GET") {
    try {
      const online = await pruneAndCount(store);
      let rooms;
      try {
        rooms = await countLiveRooms(store);
      } catch (e) {
        const now = Date.now();
        if (now - scanFailureSaidAt > 6e4) {
          scanFailureSaidAt = now;
          console.error("[presence] the room count is not answered:", failureDetail(e));
        }
      }
      res.setHeader("Cache-Control", "no-store");
      res.status(200).json(rooms === void 0 ? { online } : { online, rooms });
    } catch (e) {
      res.status(500).json({ error: "redis failed", detail: failureDetail(e) });
    }
    return;
  }
  if (req.method !== "POST") {
    res.status(405).json({ error: "method not allowed" });
    return;
  }
  const { token, leave } = req.body ?? {};
  if (typeof token !== "string" || !/^[0-9a-f]{16,64}$/.test(token)) {
    res.status(400).json({ error: "bad token" });
    return;
  }
  try {
    if (leave === true) {
      await hubPipe(store, [["zrem", ZSET, token]]);
      res.status(200).json({ ok: true });
      return;
    }
    const rl = await hubPipe(store, [
      ["set", `rl:presence:${token}`, "1", "EX", 30, "NX"]
    ]).then((r) => r[0]?.result);
    if (!rl) {
      res.status(429).json({ error: "rate limited" });
      return;
    }
    const expiresAt = Math.floor(Date.now() / 1e3) + TTL;
    await hubPipe(store, [
      ["zadd", ZSET, String(expiresAt), token],
      // The whole set self-destructs if every app disappears.
      ["expire", ZSET, String(TTL * 3)]
    ]);
    const online = await pruneAndCount(store);
    res.setHeader("Cache-Control", "no-store");
    res.status(200).json({ ok: true, online });
  } catch (e) {
    res.status(500).json({ error: "redis failed", detail: failureDetail(e) });
  }
}
