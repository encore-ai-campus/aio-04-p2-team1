import { defineConfig, loadEnv, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";
import { createLocalApiGuard } from "./dev/live-api-guard";

export default defineConfig(({ mode, command }) => {
  const localOrigin = "http://127.0.0.1:5173";
  const upstreamOrigin = "https://agentcenter.tail9fdb3c.ts.net";
  const guard = createLocalApiGuard(localOrigin, upstreamOrigin);
  // Private dev-server configuration only: never expose this as a VITE_* variable.
  const devEnv = loadEnv(mode, process.cwd(), "AGENTCENTER_DEV_");
  const session = devEnv.AGENTCENTER_DEV_SESSION_COOKIE?.trim();
  if (session && !/^[A-Za-z0-9_-]{20,512}$/.test(session)) {
    throw new Error("AGENTCENTER_DEV_SESSION_COOKIE must contain only the session cookie value.");
  }
  const apiProxy: ProxyOptions = {
    target: upstreamOrigin,
    changeOrigin: true,
    secure: true,
    configure(proxy) {
      proxy.on("proxyReq", (request, incoming) => {
        // Do not forward unrelated localhost cookies to the real server.
        request.removeHeader("cookie");
        if (session) request.setHeader("cookie", `agentcenter_session=${session}`);
        guard.forward(request, incoming);
      });
      proxy.on("proxyRes", (response) => {
        // The remote session remains server-side, never a localhost browser cookie.
        delete response.headers["set-cookie"];
      });
    },
  };
  return {
    // FastAPI가 /app/ 아래 정적 서빙할 때도 동작하도록 상대 경로
    base: "./",
    define: { "import.meta.env.AGENTCENTER_READ_ONLY_PREVIEW": JSON.stringify(command === "serve" ? "true" : "false"), "import.meta.env.AGENTCENTER_LOCAL_SKILL_MANAGE": JSON.stringify(command === "serve" ? "true" : "false") },
    server: {
      host: "127.0.0.1",
      port: 5173,
      strictPort: true,
      // Exact set_enabled and uninstall schemas only; all other writes stay blocked.
      proxy: {
        "/api": apiProxy,
      },
    },
    plugins: [react(), {
      name: "agentcenter-read-only-preview",
      apply: "serve",
      configureServer(server) {
        server.middlewares.use(guard.middleware);
      },
    }],
    build: { chunkSizeWarningLimit: 900 },
  };
});





