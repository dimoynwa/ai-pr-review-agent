// A stand-in for the REST API (app/api.py) for the Playwright tests: two tokens,
// a handful of reviews in the states the dashboard acts on, and a log of every
// decision at GET /_log; POST /_reset restores the reviews. Run: node tests/fake-api.mjs [port]
import { createServer } from "node:http";

const USERS = { "maintainer-token": "maintainer", "developer-token": "developer" };
const finding = (id, severity, agent_type) => ({
  id, review_id: 1, agent_type, severity, category: "other", summary: `Finding ${id}`,
  file_path: "app/main.py", line_start: id * 10, line_end: id * 10 + 2, suggestion: "",
  confidence: 0.9, rationale: `Rationale ${id}`,
});
const review = (id, state, extra = {}) => ({
  id, project_id: 1, project_path: "group/api", mr_iid: 40 + id, head_sha: "a1b2c3d4e5f6", state,
  partial: false, failed_agents: [], overall_confidence: 0.8, error: null,
  created_at: "2027-01-02T10:00:00Z", updated_at: "2027-01-02T10:00:00Z", ...extra,
});
let reviews;
const seed = () => reviews = {
  1: review(1, "pending_approval"), 2: review(2, "pending_approval"),
  3: review(3, "publish_failed", { error: "GitLab 502" }),
  4: review(4, "failed", { error: "LLM timeout" }),
  5: review(5, "pending_approval"), 6: review(6, "pending_approval", { merged: true }),
  7: review(7, "pending_approval"),
  8: review(8, "pending_approval", { project_path: "group/web", created_at: "2027-01-01T10:00:00Z" }),
};
seed();
const findings = { 1: [finding(1, "CRITICAL", "security"), finding(2, "HIGH", "quality"), finding(3, "LOW", "docs")] };
const log = [];
// Review 1's events, deliberately not in time order: the API sorts, the page must not reorder.
const EVENTS = [
  { ts: "2027-01-02T10:00:00.000Z", agent: "graph", event_type: "span.start", model: null, tokens_in: null,
    tokens_out: null, cost_usd: null, latency_ms: null, outcome: null },
  { ts: "2027-01-02T10:00:04.250Z", agent: "security", event_type: "llm.call", model: "gpt-5-mini", tokens_in: 1200,
    tokens_out: 300, cost_usd: 0.0125, latency_ms: 4250, outcome: "ok" },
  { ts: "2027-01-02T10:00:05.100Z", agent: "quality", event_type: "llm.call", model: "gpt-5-mini", tokens_in: 900,
    tokens_out: 0, cost_usd: 0.0075, latency_ms: 5100, outcome: "error: cancelled" },
];
const COSTS = { today_usd: 1.25, daily_budget_usd: 5,
  by_day: [{ day: "2027-01-01", cost_usd: 0.5 }, { day: "2027-01-02", cost_usd: 1.25 }],
  by_agent: [{ agent: "security", cost_usd: 1 }, { agent: "quality", cost_usd: 0.75 }] };

const moves = {  // action -> [states it is accepted in, new state]
  approve: [["pending_approval"], "approved"], reject: [["pending_approval"], "rejected"],
  close: [["pending_approval", "publish_failed", "failed", "budget_exceeded"], "closed"],
  retry: [["failed", "budget_exceeded"], "queued"], publish: [["publish_failed"], "approved"],
};

createServer(async (req, res) => {
  const send = (status, body) => { res.writeHead(status, { "Content-Type": "application/json" }); res.end(JSON.stringify(body)); };
  let raw = ""; for await (const chunk of req) raw += chunk;
  const body = raw ? JSON.parse(raw) : null;
  const url = new URL(req.url, "http://x");
  if (url.pathname === "/_log") return send(200, log);
  if (url.pathname === "/_reset") { seed(); log.length = 0; return send(200, {}); }
  const user = USERS[(req.headers.authorization ?? "").replace(/^Bearer /, "")];
  if (!user) return send(401, { detail: "invalid or missing GitLab token" });
  if (url.pathname === "/costs") return send(200, COSTS);
  if (url.pathname === "/reviews") return send(200, Object.values(reviews).map((r) => ({ ...r, findings: (findings[r.id] ?? []).length })));
  const m = url.pathname.match(/^\/reviews\/(\d+)(?:\/(\w+))?$/);
  const r = m && reviews[m[1]];
  if (!r) return send(404, { detail: "review not found" });
  if (m[2] === "events") return send(200, r.id === 1 ? EVENTS : []);
  if (m[2] === "diff") return send(200, [{ old_path: "app/main.py", new_path: "app/main.py", new_file: false,
    deleted_file: false, renamed_file: false, diff: "@@ -9,2 +9,3 @@\n ctx\n-old\n+new line 10\n+new line 11\n" }]);
  if (!m[2]) return send(200, { ...r, total_cost_usd: 0.0421, findings: findings[r.id] ?? [] });
  const action = m[2];
  if (action === "refresh") {
    if (!r.merged) return send(200, { id: r.id, state: r.state, reason: null });
    r.state = "superseded";
    return send(200, { id: r.id, state: r.state, reason: "merge request is merged" });
  }
  if (!moves[action]) return send(404, { detail: "not found" });
  if (user !== "maintainer") return send(403, { detail: "Maintainer access to the project is required" });
  const [from, to] = moves[action];
  if (!from.includes(r.state)) return send(409, { detail: `review is ${r.state}, not ${from.join(" or ")}` });
  if (action === "reject" && !body?.reason?.trim()) return send(422, { detail: "reason required" });
  r.state = to;
  log.push({ review: r.id, action, user, body });
  send(200, { id: r.id, state: to, ...(action === "approve" ? { finding_ids: body?.finding_ids ?? null } : {}) });
}).listen(Number(process.argv[2] ?? 8123));
