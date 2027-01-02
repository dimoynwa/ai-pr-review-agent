"use client";
import { useState } from "react";

// Reject needs a reason (FR-30): the button stays disabled until one is typed.
export function RejectForm({ action }: { action: (form: FormData) => void }) {
  const [reason, setReason] = useState("");
  return (
    <form action={action} className="card">
      <h3>Reject</h3>
      <label htmlFor="reject-reason">Reject reason (required)</label>
      <textarea id="reject-reason" name="reason" rows={3} value={reason} onChange={(e) => setReason(e.target.value)} />
      <button className="btn btn-danger" disabled={!reason.trim()}>Reject</button>
    </form>
  );
}
