"use server";
import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import { api, ApiError, API_URL, TOKEN_COOKIE } from "./api";

export async function login(form: FormData) {
  const token = String(form.get("token") ?? "").trim();
  // Any authenticated user may read /costs (FR-31): a cheap check of the token.
  const res = token
    ? await fetch(`${API_URL}/costs`, { headers: { Authorization: `Bearer ${token}` }, cache: "no-store" })
        .catch(() => null)
    : null;
  if (!res?.ok) {
    const why = !res ? "API unreachable or empty token" : res.status === 401 ? "Invalid token" : `API error ${res.status}`;
    redirect("/login?error=" + encodeURIComponent(why));
  }
  const https = (await headers()).get("x-forwarded-proto") === "https";
  (await cookies()).set(TOKEN_COOKIE, token, { httpOnly: true, sameSite: "strict", secure: https, path: "/" });
  redirect("/");
}

export async function logout() {
  (await cookies()).delete(TOKEN_COOKIE);
  redirect("/login");
}

/** Run one decision on review ``id`` and come back to its page with a notice or the API's error. */
async function decide(id: number, path: string, body?: unknown, notice = (r: any) => `Review is ${r.state}`) {
  let message: string;
  try {
    message = notice(await api(`/reviews/${id}/${path}`, { method: "POST", body }));
  } catch (e) {
    if (!(e instanceof ApiError)) throw e;
    redirect(`/reviews/${id}?error=${encodeURIComponent(e.message)}`);
  }
  redirect(`/reviews/${id}?notice=${encodeURIComponent(message)}`);
}

export async function approve(id: number, form: FormData) {
  const ids = form.getAll("finding").map(Number);
  if (form.get("mode") === "all") return decide(id, "approve");
  if (!ids.length) redirect(`/reviews/${id}?error=${encodeURIComponent("Select at least one finding")}`);
  return decide(id, "approve", { finding_ids: ids });
}

export async function reject(id: number, form: FormData) {
  return decide(id, "reject", { reason: String(form.get("reason") ?? "") });
}

export async function close(id: number, form: FormData) {
  const reason = String(form.get("reason") ?? "").trim();
  return decide(id, "close", reason ? { reason } : undefined);
}

export async function refresh(id: number) {
  return decide(id, "refresh", undefined,
    (r) => r.reason ? `Superseded: ${r.reason}` : `Review is current (${r.state})`);
}

export async function retry(id: number) {
  return decide(id, "retry");
}

export async function publishAgain(id: number) {
  return decide(id, "publish");
}
