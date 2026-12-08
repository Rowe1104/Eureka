import { notFound } from "next/navigation";
import { isCatalogView, isRef } from "../../../display-data";
import { DisplayPage } from "../../../research-display";

export default async function ResearchRoute({
  params,
  searchParams,
}: {
  params: Promise<{ view: string; record?: string[] }>;
  searchParams: Promise<{ goal?: string | string[] }>;
}) {
  const { view, record = [] } = await params;
  const { goal } = await searchParams;
  const [ref] = record;
  if (
    !isCatalogView(view) ||
    record.length > 1 ||
    (ref && !isRef(ref)) ||
    (goal !== undefined && (typeof goal !== "string" || !isRef(goal)))
  )
    notFound();
  return (
    <DisplayPage
      key={[view, ref, goal].join(":")}
      view={view}
      ref={ref}
      goal={goal}
    />
  );
}
