import { api, ApiError, type ReviewDetail } from "../../api";
import { approve, close, publishAgain, refresh, reject, retry } from "../../actions";
import { Flash } from "../../Flash";
import { Diff, type FileDiff } from "./Diff";
import { RejectForm } from "./RejectForm";

// The states the API accepts each action in (app/api.py); other states hide the button.
const CLOSABLE = ["pending_approval", "publish_failed", "failed", "budget_exceeded"];
const RETRYABLE = ["failed", "budget_exceeded"];
const REFRESHABLE = ["queued", "running", "pending_approval", "approved", "publish_failed"];

export default async function ReviewPage({ params, searchParams }: {
  params: Promise<{ id: string }>; searchParams: Promise<{ error?: string; notice?: string }>;
}) {
  const id = Number((await params).id);
  const { error, notice } = await searchParams;
  const [r, diff] = await Promise.all([
    api<ReviewDetail>(`/reviews/${id}`),
    api<FileDiff[]>(`/reviews/${id}/diff`).catch((e) => { if (e instanceof ApiError) return e.message; throw e; }),
  ]);
  const pending = r.state === "pending_approval";
  return <>
    <p><a href="/">← Queue</a></p>
    <div className="title">
      <h1>Review #{r.id}: {r.project_path} !{r.mr_iid}</h1>
      <div className="toolbar">
        <a className="btn" href={`/reviews/${id}/trace`}>Trace</a>
        {r.state === "publish_failed" && <form action={publishAgain.bind(null, id)}><button className="btn btn-primary">Publish again</button></form>}
        {RETRYABLE.includes(r.state) && <form action={retry.bind(null, id)}><button className="btn">Retry</button></form>}
        {REFRESHABLE.includes(r.state) && <form action={refresh.bind(null, id)}><button className="btn">Refresh</button></form>}
      </div>
    </div>
    <Flash error={error} notice={notice} />
    <p>
      <span className={`state state-${r.state}`}>{r.state}</span>
      {r.partial && ` partial, failed: ${r.failed_agents.join(", ")} ·`}{" "}
      confidence {r.overall_confidence?.toFixed(2) ?? "–"} · cost ${r.total_cost_usd.toFixed(4)} ·
      head <code>{r.head_sha.slice(0, 8)}</code>
    </p>
    {r.error && <p className="error">{r.error}</p>}

    <h2>Findings</h2>
    <form id="approve" action={approve.bind(null, id)}>
      <table>
        <thead><tr>{pending && <th />}<th>Severity</th><th>Agent</th><th>Location</th><th>Finding</th></tr></thead>
        <tbody>{r.findings.map((f) => (
          <tr key={f.id}>
            {pending && <td><input type="checkbox" name="finding" value={f.id} defaultChecked
                                   aria-label={`Select finding ${f.id}`} /></td>}
            <td className={`sev-${f.severity}`}>#{f.id} {f.severity}</td>
            <td>{f.agent_type}<br /><span className="muted">{f.category}</span></td>
            <td><a href={`#L-${f.file_path}-${f.line_start}`}><code>{f.file_path}:{f.line_start}
              {f.line_end !== f.line_start && `-${f.line_end}`}</code></a></td>
            <td>
              <b>{f.summary}</b>
              <p>{f.rationale}</p>
              {f.suggestion && <p className="muted">Suggestion: {f.suggestion}</p>}
              <span className="muted">confidence {f.confidence.toFixed(2)}</span>
            </td>
          </tr>))}
        </tbody>
      </table>
      {!r.findings.length && <p className="muted">No findings.</p>}
    </form>

    {(pending || CLOSABLE.includes(r.state)) && <div className="decisions">
      {pending && <div className="card">
        <h3>Approve</h3>
        <p className="muted">Publishes the findings on the MR.</p>
        <div className="toolbar">
          <button form="approve" className="btn btn-primary" name="mode" value="all">Approve all</button>
          <button form="approve" className="btn" name="mode" value="selected">Approve selected</button>
        </div>
      </div>}
      {pending && <RejectForm action={reject.bind(null, id)} />}
      {CLOSABLE.includes(r.state) && <form action={close.bind(null, id)} className="card">
        <h3>Close</h3>
        <label htmlFor="close-reason">Close reason (optional)</label>
        <textarea id="close-reason" name="reason" rows={3} />
        <button className="btn">Close without publishing</button>
      </form>}
    </div>}

    <h2>Diff</h2>
    {typeof diff === "string" ? <p className="error">Diff unavailable: {diff}</p> : <Diff files={diff} findings={r.findings} />}
  </>;
}
