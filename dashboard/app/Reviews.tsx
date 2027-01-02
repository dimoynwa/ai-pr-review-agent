import type { Review } from "./api";

// ponytail: the server's time zone (TZ) decides the day; fine while it runs where its users are.
const day = (iso: string) => new Date(iso).toLocaleDateString("sv-SE");
export const STATES = ["queued", "running", "pending_approval", "approved", "published", "publish_failed",
  "rejected", "closed", "superseded", "failed", "budget_exceeded"];

export type Filter = { project?: string; state?: string; date?: string };

export function applyFilter(reviews: Review[], { project, state, date }: Filter) {
  return reviews.filter((r) => (!project || r.project_path === project) && (!state || r.state === state)
    && (!date || day(r.created_at) === date));
}

/** Project, optional state, and created-date filters as a GET form on ``path``. */
export function Filters({ reviews, filter, path, withState }: {
  reviews: Review[]; filter: Filter; path: string; withState?: boolean;
}) {
  const projects = [...new Set(reviews.map((r) => r.project_path))].sort();
  return (
    <form className="filters" action={path}>
      <label>Project{" "}
        <select name="project" defaultValue={filter.project ?? ""}>
          <option value="">All</option>
          {projects.map((p) => <option key={p}>{p}</option>)}
        </select>
      </label>
      {withState && <label>State{" "}
        <select name="state" defaultValue={filter.state ?? ""}>
          <option value="">All</option>
          {STATES.map((s) => <option key={s}>{s}</option>)}
        </select>
      </label>}
      <label>Created on <input type="date" name="date" defaultValue={filter.date ?? ""} /></label>
      <button className="btn">Filter</button>
      {(filter.project || filter.state || filter.date) && <a href={path}>Clear</a>}
    </form>
  );
}

export function ReviewTable({ reviews, showError }: { reviews: Review[]; showError?: boolean }) {
  if (!reviews.length) return <p className="muted">None.</p>;
  return (
    <table className="rows">
      <thead><tr><th>Review</th><th>Project</th><th>MR</th><th>State</th><th>Findings</th>
        <th>Confidence</th><th>Created</th>{showError && <th>Error</th>}</tr></thead>
      <tbody>{reviews.map((r) => (
        <tr key={r.id}>
          <td><a className="row-link" href={`/reviews/${r.id}`}>#{r.id}</a></td>
          <td>{r.project_path}</td><td>!{r.mr_iid}</td>
          <td>{r.state}{r.partial && " (partial)"}</td><td>{r.findings}</td>
          <td>{r.overall_confidence?.toFixed(2) ?? "–"}</td>
          <td>{new Date(r.created_at).toLocaleString("en-GB")}</td>
          {showError && <td>{r.error}</td>}
        </tr>))}
      </tbody>
    </table>
  );
}
