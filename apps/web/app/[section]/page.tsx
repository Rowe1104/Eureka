import { notFound } from "next/navigation";
import { PublicPage } from "../observatory";
const pages = [
  "explore",
  "discoveries",
  "research",
  "methods",
  "network",
  "participate",
  "about",
] as const;
export function generateStaticParams() {
  return pages.map((section) => ({ section }));
}
export default async function Page({
  params,
}: {
  params: Promise<{ section: string }>;
}) {
  const { section } = await params;
  const id = pages.find((p) => p === section);
  if (!id) notFound();
  return <PublicPage id={id} />;
}
