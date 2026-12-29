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

// ../OnlyHumans-main/api/gk.ts
var gk_exports = {};
__export(gk_exports, {
  default: () => gk
});
module.exports = __toCommonJS(gk_exports);
function gk(_req, res) {
  const gkB64 = process.env.OH_GK_B64;
  const version = process.env.OH_GK_VERSION;
  if (!gkB64 || !version) {
    res.status(503).json({ error: "portal key not configured" });
    return;
  }
  res.setHeader("Cache-Control", "public, max-age=60");
  res.status(200).json({ version, gk_b64: gkB64 });
}
