// Encode, then decode, React Router's turbo-stream with the real library.
//   node turbo.cjs encode <fixture.json>   -> stream on stdout
//   node turbo.cjs decode                  -> stream on stdin, JSON on stdout
// Fixtures are JSON; a key `__promise__` wraps a value that is sent deferred.
const path = require("path");
const ts = require(path.join(process.env.TURBO_STREAM, "dist/turbo-stream.js"));

function revive(v) {
  if (Array.isArray(v)) return v.map(revive);
  if (v && typeof v === "object") {
    if ("__promise__" in v) return new Promise((r) => setTimeout(() => r(revive(v.__promise__)), 5));
    const o = {};
    for (const [k, x] of Object.entries(v)) o[k] = revive(x);
    return o;
  }
  return v;
}

async function settle(v) {
  v = await v;
  if (Array.isArray(v)) return Promise.all(v.map(settle));
  if (v && typeof v === "object") {
    const o = {};
    for (const [k, x] of Object.entries(v)) o[k] = await settle(x);
    return o;
  }
  return v;
}

async function main() {
  const [mode, file] = process.argv.slice(2);
  if (mode === "encode") {
    const input = revive(JSON.parse(require("fs").readFileSync(file, "utf8")));
    const reader = ts.encode(input).getReader();
    const dec = new TextDecoder();
    let out = "";
    for (;;) { const { done, value } = await reader.read(); if (done) break; out += dec.decode(value); }
    process.stdout.write(out);
  } else {
    const text = require("fs").readFileSync(0, "utf8");
    const stream = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode(text)); c.close(); } });
    const decoded = await ts.decode(stream);
    const value = await settle(decoded.value);
    await decoded.done;
    process.stdout.write(JSON.stringify(value));
  }
}
main().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
