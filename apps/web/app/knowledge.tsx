import { type Row } from "./data";
import { useEssence } from "./essence";
import { type OpenRecord } from "./methods";

export type KnowledgeFilters = { claim_ref?: string; source_ref?: string };

const uuid = "[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}";

export function KnowledgeSearch({
  filters,
  search,
  history,
}: {
  filters?: KnowledgeFilters;
  search: (filters: KnowledgeFilters) => void;
  history: (revision: string) => void;
}) {
  const { t } = useEssence();
  return (
    <>
      <p className="notice">
        {t(
          "Browse authorized knowledge in this project. Filter by exact claim ID or linked source version UUID. With both, the revision must match both filters. Recorded failures, inconclusive results and counterexamples appear when registered as knowledge. Execution failures are recorded under Tasks & permits.",
          "浏览当前项目的授权知识。可按精确主张编号或关联来源版本 UUID 筛选，同时填写时须满足两项条件。已登记为知识的失败、未定及反例会出现在这里。执行故障记录见「任务与许可」。",
        )}
      </p>
      <div className="tools">
        <form
          onSubmit={(event) => {
            event.preventDefault();
            const fields = new FormData(event.currentTarget);
            const claim = String(fields.get("claim"));
            const source = String(fields.get("source"));
            search({
              ...(claim && { claim_ref: claim }),
              ...(source && { source_ref: source }),
            });
          }}
        >
          <label>
            {t("Claim UUID", "主张 UUID")}
            <input
              name="claim"
              pattern={uuid}
              defaultValue={filters?.claim_ref}
            />
          </label>
          <label>
            {t("Source version UUID", "来源版本 UUID")}
            <input
              name="source"
              pattern={uuid}
              defaultValue={filters?.source_ref}
            />
          </label>
          <button>{t("Search knowledge", "检索知识")}</button>
        </form>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            history(String(new FormData(event.currentTarget).get("revision")));
          }}
        >
          <label>
            {t("Knowledge revision UUID", "知识修订 UUID")}
            <input name="revision" pattern={uuid} required />
          </label>
          <button>{t("Look up revision history", "查询修订历史")}</button>
        </form>
      </div>
      <p className="meta">
        {t(
          "Withdrawn revisions are available by exact UUID when authorized.",
          "获准查看的撤回修订可按精确 UUID 查询。",
        )}
      </p>
    </>
  );
}

export function KnowledgeResults({
  rows,
  open,
}: {
  rows: Row[];
  open: OpenRecord;
}) {
  const { t } = useEssence();
  if (!rows.length)
    return (
      <p role="status">
        {t("No authorized knowledge matches.", "没有匹配的授权知识。")}
      </p>
    );
  return (
    <ol className="timeline">
      {rows.map((row) => (
        <li key={String(row.revision_ref)}>
          <h3>{String(row.summary)}</h3>
          <p>
            {t("Scope", "适用范围")} · {String(row.scope)}
          </p>
          <button
            className="link"
            onClick={() => open("knowledge", String(row.revision_ref))}
          >
            {t("View knowledge revision", "查看知识修订")} ·{" "}
            {String(row.revision_ref)}
          </button>
        </li>
      ))}
    </ol>
  );
}

export function KnowledgeReuse({ row }: { row: Row }) {
  const { t } = useEssence();
  return (
    <p className="notice">
      {row.retracted_at
        ? t(
            "Withdrawn · Authorized history only. Reuse is blocked.",
            "已撤回 · 仅供授权历史查阅。已禁止复用。",
          )
        : t(
            "Use this record within its recorded scope and exact sources. Rechecking the same material adds zero independent units.",
            "复核限于记录的适用范围和精确来源。重用同一材料进行复核新增独立单位数为零。",
          )}
    </p>
  );
}
