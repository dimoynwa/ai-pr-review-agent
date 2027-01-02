import { api, type Review } from "./api";
import { applyFilter, Filters, ReviewTable, type Filter } from "./Reviews";

const ATTENTION = ["publish_failed", "failed", "budget_exceeded"];

export default async function Queue({ searchParams }: { searchParams: Promise<Filter> }) {
  const { project, date } = await searchParams;
  const all = await api<Review[]>("/reviews");
  const reviews = applyFilter(all, { project, date });
  return <>
    <Filters reviews={all} filter={{ project, date }} path="/" />
    <h1>Pending approval</h1>
    <ReviewTable reviews={reviews.filter((r) => r.state === "pending_approval")} />
    <h2>Needs attention</h2>
    <ReviewTable reviews={reviews.filter((r) => ATTENTION.includes(r.state))} showError />
  </>;
}
