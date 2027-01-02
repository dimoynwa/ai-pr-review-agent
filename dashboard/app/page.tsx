import { api, type Review } from "./api";

const ATTENTION = ["publish_failed", "failed", "budget_exceeded"];
// ponytail: the server's time zone (TZ) decides the day; fine while it runs where its users are.
const day = (iso: string) => new Date(iso).toLocaleDateString("sv-SE");

function Table({ reviews, showError }: { reviews: Review[]; showError?: boolean }) {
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

export default async function Queue({ searchParams }: { searchParams: Promise<{ project?: string; date?: string }> }) {
  const { project = "", date = "" } = await searchParams;
  const all = await api<Review[]>("/reviews");
  const projects = [...new Set(all.map((r) => r.project_path))].sort();
  const reviews = all.filter((r) => (!project || r.project_path === project) && (!date || day(r.created_at) === date));
  return <>
    <form className="filters">
      <label>Project{" "}
        <select name="project" defaultValue={project}>
          <option value="">All</option>
          {projects.map((p) => <option key={p}>{p}</option>)}
        </select>
      </label>
      <label>Created on <input type="date" name="date" defaultValue={date} /></label>
      <button className="btn">Filter</button>
      {(project || date) && <a href="/">Clear</a>}
    </form>
    <h1>Pending approval</h1>
    <Table reviews={reviews.filter((r) => r.state === "pending_approval")} />
    <h2>Needs attention</h2>
    <Table reviews={reviews.filter((r) => ATTENTION.includes(r.state))} showError />
  </>;
}
