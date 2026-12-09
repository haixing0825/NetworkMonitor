// Fails the build when the bundle references anything off-origin (spec: 零外链).
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const out = fileURLToPath(new URL("../../app/web_static", import.meta.url));
const offenders = [];
const walk = (dir) => {
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) { walk(path); continue; }
    if (!/\.(html|css|js)$/.test(name)) continue;
    const text = readFileSync(path, "utf8");
    // src/href/url()/import pointing at http(s) or protocol-relative URLs.
    const re = /(?:src|href)\s*=\s*["'](?:https?:)?\/\/|url\(\s*["']?(?:https?:)?\/\/|@import\s+["'](?:https?:)?\/\/|import\(\s*["']https?:\/\//g;
    if (re.test(text)) offenders.push(path);
  }
};
walk(out);
readFileSync(join(out, "index.html"));
if (offenders.length) {
  console.error("External references found in build output:\n" + offenders.join("\n"));
  process.exit(1);
}
console.log("assert-no-external: OK (" + out + ")");
