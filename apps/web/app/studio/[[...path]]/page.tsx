import { notFound, permanentRedirect } from "next/navigation";
import { isCatalogView, isRef, legacyViews } from "../../display-data";

export default async function FormerStudio({
  params,
  searchParams,
}: {
  params: Promise<{ path?: string[] }>;
  searchParams: Promise<{ ref?: string | string[]; goal?: string | string[] }>;
}) {
  const { path = [] } = await params;
  const { ref: queryRef, goal } = await searchParams;
  const [section, record] = path;
  if (!section) permanentRedirect("/research");
  const view = Object.hasOwn(legacyViews, section)
    ? legacyViews[section]
    : section;
  const ref = record ?? queryRef;
  if (
    !isCatalogView(view) ||
    path.length > 2 ||
    (ref !== undefined && (typeof ref !== "string" || !isRef(ref))) ||
    (goal !== undefined && (typeof goal !== "string" || !isRef(goal)))
  )
    notFound();
  permanentRedirect(
    `/research/${view}${ref ? "/" + ref : ""}${goal ? "?goal=" + goal : ""}`,
  );
}
