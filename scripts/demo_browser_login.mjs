// Local development preview: place an existing demo session in the browser.
// Bind to loopback only. Never log or include the session token in the URL.
//
// Usage:
//   node demo_browser_login.mjs <session-token-file>
//       단일 계정 — http://127.0.0.1:8002/ 로 들어가면 로그인된다(기존 방식).
//   node demo_browser_login.mjs admin=<token-file> user=<token-file> ...
//       여러 계정 — http://127.0.0.1:8002/admin , /user 처럼 이름 경로로 들어가
//       그 계정으로 전환한다. / 는 선택 화면, /logout 은 쿠키 삭제.
// 포트는 환경변수 AGENTCENTER_LOGIN_PORT(기본 8002)로 바꿀 수 있다.
import { readFileSync } from "node:fs";
import { createServer } from "node:http";

const args = process.argv.slice(2);
if (args.length === 0) {
  console.error("usage: node demo_browser_login.mjs <token-file> | name=<token-file> ...");
  process.exit(2);
}

const TOKEN_RE = /^[A-Za-z0-9_-]{32,}$/;
const NAME_RE = /^[a-z][a-z0-9_-]{0,31}$/;
const accounts = new Map();
for (const arg of args) {
  const eq = arg.indexOf("=");
  const name = eq > 0 ? arg.slice(0, eq) : "";
  const file = eq > 0 ? arg.slice(eq + 1) : arg;
  if (eq > 0 && (!NAME_RE.test(name) || name === "logout")) {
    console.error(`invalid account name: ${name}`);
    process.exit(2);
  }
  const token = readFileSync(file, "utf8").trim();
  if (!TOKEN_RE.test(token)) {
    console.error(`invalid demo session token file: ${file}`);
    process.exit(2);
  }
  accounts.set(name || "", token);
}
const single = accounts.size === 1 && accounts.has("");
const PORT = Number(process.env.AGENTCENTER_LOGIN_PORT || 8002);
const TARGET = "http://127.0.0.1:8000/app/?demo=0";

function cookie(value, maxAge) {
  return `agentcenter_session=${value}; Path=/; HttpOnly; SameSite=Lax; Max-Age=${maxAge}`;
}

const server = createServer((request, response) => {
  if (request.method !== "GET") {
    response.writeHead(405).end();
    return;
  }
  const path = (request.url || "").split("?")[0];
  const key = path === "/" ? "" : path.slice(1);

  if (single && path === "/") {
    response.writeHead(302, { "Cache-Control": "no-store", "Set-Cookie": cookie(accounts.get(""), 3600), Location: TARGET }).end();
    return;
  }
  if (path === "/logout") {
    response.writeHead(302, { "Cache-Control": "no-store", "Set-Cookie": cookie("", 0), Location: TARGET }).end();
    return;
  }
  if (!single && path === "/") {
    const links = [...accounts.keys()].map((n) => `<li><a href="/${n}">${n}</a></li>`).join("");
    response
      .writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" })
      .end(`<!doctype html><meta charset="utf-8"><title>demo login</title><h1>demo login</h1><ul>${links}<li><a href="/logout">logout</a></li></ul>`);
    return;
  }
  if (!single && key && accounts.has(key)) {
    response.writeHead(302, { "Cache-Control": "no-store", "Set-Cookie": cookie(accounts.get(key), 3600), Location: TARGET }).end();
    return;
  }
  response.writeHead(404).end();
});

server.listen(PORT, "127.0.0.1", () => {
  const names = single ? "" : ` accounts: ${[...accounts.keys()].join(", ")}`;
  console.log(`Demo browser entry ready at http://127.0.0.1:${PORT}/${names}`);
});
