import { notFound } from "next/navigation";
import { isCatalogView, isRef } from "../../../display-data";
import { DisplayPage } from "../../../research-display";

export default async function ResearchRoute({
  params,
  searchParams,
}: {
  params: Promise<{ view: string; record?: string[] }>;
  searchParams: Promise<{
    goal?: string | string[];
    claim?: string | string[];
    source?: string | string[];
  }>;
}) {
  const { view, record = [] } = await params;
  const { goal, claim, source } = await searchParams;
  const [ref] = record;
  if (
    !isCatalogView(view) ||
    record.length > 1 ||
    (ref && !isRef(ref)) ||
    (goal !== undefined && (typeof goal !== "string" || !isRef(goal))) ||
    (claim &&
      (view !== "knowledge" || typeof claim !== "string" || !isRef(claim))) ||
    (source &&
      (view !== "knowledge" || typeof source !== "string" || !isRef(source)))
  )
    notFound();
  return (
    <DisplayPage
      key={[view, ref, goal, claim, source].join(":")}
      view={view}
      recordRef={ref}
      goal={goal}
      claim={claim || undefined}
      source={source || undefined}
    />
  );
}
