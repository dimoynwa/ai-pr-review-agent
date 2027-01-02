import { defineConfig } from "@playwright/test";

// The dashboard (built beforehand with `npm run build`) against tests/fake-api.mjs.
// The fake keeps state, so the tests run in order in one worker.
export default defineConfig({
  testDir: "tests",
  workers: 1,
  use: { baseURL: "http://localhost:3100" },
  webServer: [
    { command: "node tests/fake-api.mjs 8123", port: 8123 },
    { command: "npx next start -p 3100", port: 3100, env: { API_URL: "http://localhost:8123" } },
  ],
});
