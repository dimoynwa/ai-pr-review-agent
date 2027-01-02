import { api } from "../../../api";

type Event = { ts: string; agent: string | null; event_type: string; model: string | null;
  tokens_in: number | null; tokens_out: number | null; cost_usd: number | null; latency_ms: number | null;
  outcome: string | null };

export default async function Trace({ params }: { params: Promise<{ id: string }> }) {
  const id = Number((await params).id);
  const events = await api<Event[]>(`/reviews/${id}/events`);  // in timestamp order (FR-21)
  const total = events.reduce((s, e) => s + (e.cost_usd ?? 0), 0);
  return <>
    <p><a href={`/reviews/${id}`}>← Review #{id}</a></p>
    <h1>Trace of review #{id}</h1>
    <p>{events.length} events · total cost <b>${total.toFixed(4)}</b></p>
    {events.length ? <table className="trace">
      <thead><tr><th>Time</th><th>Agent</th><th>Type</th><th>Model</th><th className="num">Latency</th>
        <th className="num">Tokens in / out</th><th className="num">Cost</th><th>Outcome</th></tr></thead>
      <tbody>{events.map((e, i) => (
        <tr key={i} className={e.outcome?.startsWith("error") ? "failed" : undefined}>
          <td>{new Date(e.ts).toLocaleTimeString("en-GB", { hour12: false, fractionalSecondDigits: 3 } as Intl.DateTimeFormatOptions)}</td>
          <td>{e.agent ?? "–"}</td><td>{e.event_type}</td><td>{e.model ?? "–"}</td>
          <td className="num">{e.latency_ms != null ? `${e.latency_ms} ms` : "–"}</td>
          <td className="num">{e.tokens_in != null ? `${e.tokens_in} / ${e.tokens_out ?? 0}` : "–"}</td>
          <td className="num">{e.cost_usd != null ? `$${e.cost_usd.toFixed(6)}` : "–"}</td>
          <td className="outcome">{e.outcome}</td>
        </tr>))}
      </tbody>
    </table> : <p className="muted">No events.</p>}
  </>;
}
