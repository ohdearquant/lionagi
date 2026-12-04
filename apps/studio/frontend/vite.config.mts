import { defineConfig } from "vitest/config";
import type { Plugin } from "vite";
import react from "@vitejs/plugin-react";
import { TanStackRouterVite } from "@tanstack/router-plugin/vite";
import path from "path";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";

const topologyFile = path.resolve(
  __dirname,
  "../backend/src/lionagi_studio/engine_topologies.json",
);

// The hosted Studio (lion-studio.khive.ai and any Vercel preview) is a static,
// local-first deploy: its origin has no API of its own, the page talks to the
// operator's own `li studio` daemon on loopback. resolveApiBase() otherwise
// falls through to same-origin — correct for a single-origin Docker/reverse-proxy
// build, wrong here, where same-origin /api/* hits the SPA rewrite and returns
// index.html. So on Vercel builds ONLY (VERCEL=1 is set by every Vercel build,
// Git-integration or CLI), inject the loopback base as the highest-priority
// runtime override. Gating on VERCEL keeps source/Docker single-origin builds
// (which run the same `vite build`) on their correct same-origin default.
// Loopback http from an https page is exempt from mixed-content blocking.
export function hostedApiBaseInjector(env: NodeJS.ProcessEnv = process.env): Plugin {
  const onVercel = env.VERCEL === "1";
  const base = env.STUDIO_HOSTED_API_BASE ?? "http://127.0.0.1:8765";
  return {
    name: "studio-hosted-api-base",
    apply: "build",
    transformIndexHtml() {
      if (!onVercel) return;
      return [
        {
          tag: "script",
          children: `window.__STUDIO_API_BASE__=${JSON.stringify(base)};`,
          injectTo: "head-prepend",
        },
      ];
    },
  };
}

// The e2e harness points this at a seeded daemon on a dynamically-allocated
// free port (see e2e/global-setup.ts); everyone else keeps the default 8765.
// 127.0.0.1, not localhost: the daemon binds IPv4 explicitly, and on hosts
// where localhost resolves to ::1 first, proxying to it would fail even
// though preview itself (bound to --host 127.0.0.1) is healthy.
// STUDIO_API_URL overrides the whole target (e.g. an isolated dev daemon).
const apiTarget =
  process.env.STUDIO_API_URL ?? `http://127.0.0.1:${process.env.STUDIO_E2E_API_PORT ?? "8765"}`;

// changeOrigin false: the proxy passes the page's own Host on, so a page that pairs
// through it sends the daemon a same-origin request (lionhub/src/lionhub/serve/daemon/services/pairing.py),
// and the daemon answers its loopback names on any port. A target given as a bare string
// would get changeOrigin true and send the target's Host instead.
const daemonProxy = { target: apiTarget, changeOrigin: false };

export const studioProxy = {
  "/api": daemonProxy,
  "/health": daemonProxy,
  "/openapi.json": daemonProxy,
};

export default defineConfig({
  define: {
    __ENGINE_TOPOLOGY_VERSION__: JSON.stringify(
      createHash("sha256").update(readFileSync(topologyFile)).digest("hex"),
    ),
  },
  plugins: [
    TanStackRouterVite({
      routesDirectory: "./src/routes",
      generatedRouteTree: "./src/routeTree.gen.ts",
      autoCodeSplitting: true,
    }),
    react(),
    hostedApiBaseInjector(),
  ],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    proxy: studioProxy,
    fs: { allow: [__dirname, topologyFile] },
  },
  // `vite preview` serves the production build the same way the e2e harness
  // does: a single static origin proxying /api server-side, so the browser
  // never needs CORS and resolveApiBase() picks up the same-origin ("") path.
  preview: {
    proxy: studioProxy,
  },
  build: {
    // Keep two large, independently stable payload families out of the shell.
    // Broad node_modules chunking creates circular React/Zustand imports under
    // Rolldown; these exact boundaries have one-way dependencies and preserve
    // route-level splitting.
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "locale",
              test: /src[\\/]messages[\\/]/,
              maxSize: 100_000,
              priority: 2,
            },
            {
              name: "markdown",
              test: /node_modules[\\/]react-markdown[\\/]/,
              priority: 1,
            },
          ],
        },
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    // e2e/ holds Playwright specs (see playwright.config.ts) -- a different
    // test runner with its own test()/expect(), never vitest's.
    exclude: ["e2e/**", "node_modules/**"],
    // Pins the process timezone so any test asserting a rendered clock value
    // (e.g. runLabel's local-time disambiguator) gets the same digits on
    // every machine and in CI, instead of only passing in the author's TZ.
    env: { TZ: "UTC" },
  },
});
