// Server-side only: the browser never sees the token or the API (FR-30, NFR-3).
import "server-only";
import { cookies } from "next/headers";
import { redirect } from "next/navigation";

export const API_URL = process.env.API_URL ?? "http://localhost:8000";
export const TOKEN_COOKIE = "token";

export type Finding = {
  id: number; agent_type: string; severity: string; category: string; summary: string;
  file_path: string; line_start: number; line_end: number; suggestion: string;
  confidence: number; rationale: string;
};
export type Review = {
  id: number; project_path: string; mr_iid: number; head_sha: string; state: string;
  partial: boolean; failed_agents: string[]; overall_confidence: number | null;
  error: string | null; created_at: string; findings: number;
};
export type ReviewDetail = Omit<Review, "findings"> & { total_cost_usd: number; findings: Finding[] };

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

/** Call the REST API with the caller's token; no token or a 401 sends the user to /login. */
export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const token = (await cookies()).get(TOKEN_COOKIE)?.value;
  if (!token) redirect("/login");
  const res = await fetch(`${API_URL}${path}`, {
    method: init.method ?? "GET",
    headers: { Authorization: `Bearer ${token}`, ...(init.body ? { "Content-Type": "application/json" } : {}) },
    body: init.body ? JSON.stringify(init.body) : undefined,
    cache: "no-store",
  });
  if (res.status === 401) redirect("/login?error=" + encodeURIComponent("Session expired, log in again"));
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const detail = data?.detail;
    const text = typeof detail === "string" ? detail : detail?.message ?? JSON.stringify(detail ?? res.statusText);
    throw new ApiError(res.status, `${res.status}: ${text}`);
  }
  return data as T;
}
