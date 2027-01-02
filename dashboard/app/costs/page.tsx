import { api } from "../api";

type Costs = { today_usd: number; daily_budget_usd: number;
  by_day: { day: string; cost_usd: number }[]; by_agent: { agent: string | null; cost_usd: number }[] };

const usd = (v: number) => `$${v.toFixed(4)}`;

function Bars({ rows }: { rows: { label: string; value: number }[] }) {
  const max = Math.max(...rows.map((r) => r.value), 0) || 1;
  if (!rows.length) return <p className="muted">No spend in the last 7 days.</p>;
  return (
    <table className="bars">
      <tbody>{rows.map((r) => (
        <tr key={r.label}>
          <td>{r.label}</td>
          <td className="num">{usd(r.value)}</td>
          <td className="bar-cell"><div className="bar" style={{ width: `${(r.value / max) * 100}%` }} /></td>
        </tr>))}
      </tbody>
    </table>
  );
}

export default async function CostsPage() {
  const c = await api<Costs>("/costs");
  const used = c.daily_budget_usd ? c.today_usd / c.daily_budget_usd : 0;
  return <>
    <h1>Costs</h1>
    <div className="card today">
      <h3>Today (UTC)</h3>
      <p><b className="big">{usd(c.today_usd)}</b> of {usd(c.daily_budget_usd)} daily budget ({(used * 100).toFixed(1)}%)</p>
      <div className="meter" role="meter" aria-valuenow={c.today_usd} aria-valuemin={0} aria-valuemax={c.daily_budget_usd}
           aria-label="Today's spend against the daily budget">
        <div className={used >= 1 ? "over" : used >= 0.8 ? "warn" : ""} style={{ width: `${Math.min(used, 1) * 100}%` }} />
      </div>
    </div>
    <h2>Per agent, last 7 days</h2>
    <Bars rows={c.by_agent.map((a) => ({ label: a.agent ?? "(none)", value: a.cost_usd }))} />
    <h2>Per day, last 7 days</h2>
    <Bars rows={c.by_day.map((d) => ({ label: d.day, value: d.cost_usd }))} />
  </>;
}
