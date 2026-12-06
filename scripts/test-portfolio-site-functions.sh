#!/usr/bin/env bash
# Runs the CloudFront functions of modules/portfolio-site under node, rendered the way Terraform renders them, and checks
# the URL rewrites and the origin guard. It prints each case and the count, and exits non-zero on any failure or on zero cases.
set -euo pipefail
cd "$(dirname "$0")/.."
command -v node >/dev/null || { echo "node is not installed." >&2; exit 1; }
node - <<'JS'
const fs = require("fs");
const dir = "modules/portfolio-site/functions";
const secret = "A".repeat(40);
const guard = fs.readFileSync(`${dir}/origin-guard.js`, "utf8").replace("__SECRET__", secret);
const render = (file, guarded) => fs.readFileSync(`${dir}/${file}`, "utf8").replace("  __ORIGIN_GUARD__\n", guarded ? guard : "");
const load = (src) => new Function(`${src}\nreturn handler;`)();
const ev = (uri, headers = {}) => ({ request: { uri, headers } });
let n = 0, bad = 0;
const check = (name, got, want) => { n++; const ok = JSON.stringify(got) === JSON.stringify(want); if (!ok) bad++; console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : ` got ${JSON.stringify(got)}`}`); };

const pages = load(render("index-rewrite-pages.js", false));
check("pages: / -> /index.html", pages(ev("/")).uri, "/index.html");
check("pages: /work -> /work.html", pages(ev("/work")).uri, "/work.html");
check("pages: /app.js unchanged", pages(ev("/app.js")).uri, "/app.js");

const dirs = load(render("index-rewrite-directories.js", false));
check("dirs: /guide/ -> /guide/index.html", dirs(ev("/guide/")).uri, "/guide/index.html");
check("dirs: /guide -> 301 /guide/", [dirs(ev("/guide")).statusCode, dirs(ev("/guide")).headers.location.value], [301, "/guide/"]);
check("dirs: /_astro/a.css unchanged", dirs(ev("/_astro/a.css")).uri, "/_astro/a.css");

check("dirs: //evil.com/x redirects within the site", dirs(ev("//evil.com/x")).headers.location.value, "/evil.com/x/");
check("dirs: ///evil.com redirects within the site", dirs(ev("///evil.com")).headers.location.value, "/evil.com/");
for (const f of ["index-rewrite-pages.js", "index-rewrite-directories.js"]) {
  for (const g of [false, true]) {
    const r = render(f, g);
    check(`render ${f} guard=${g}: no placeholder left`, /__ORIGIN_GUARD__|__SECRET__/.test(r), false);
  }
}

const guarded = load(render("index-rewrite-directories.js", true));
check("guard: no header -> 403", guarded(ev("/guide/")).statusCode, 403);
check("guard: wrong value -> 403", guarded(ev("/guide/", { "x-docs-origin": { value: "wrong" } })).statusCode, 403);
check("guard: right value passes", guarded(ev("/guide/", { "x-docs-origin": { value: secret } })).uri, "/guide/index.html");
check("guard: secret is not in the unguarded render", render("index-rewrite-directories.js", false).includes(secret), false);

console.log(`functions: ${n} cases, ${bad} failed`);
if (n === 0 || bad > 0) process.exit(1);
JS
