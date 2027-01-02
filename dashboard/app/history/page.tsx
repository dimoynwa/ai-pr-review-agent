import { api, type Review } from "../api";
import { applyFilter, Filters, ReviewTable, type Filter } from "../Reviews";

export default async function History({ searchParams }: { searchParams: Promise<Filter> }) {
  const filter = await searchParams;
  const all = await api<Review[]>("/reviews");  // the 7-day retention window (FR-27)
  return <>
    <Filters reviews={all} filter={filter} path="/history" withState />
    <h1>History</h1>
    <ReviewTable reviews={applyFilter(all, filter)} showError />
  </>;
}
