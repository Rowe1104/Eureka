import { isRow, type Row } from "./data";
import { type OpenRecord } from "./methods";
import { Equivalent, Grid, useFormat } from "./presentation";

export function DecisionRounds({
  rows,
  open,
}: {
  rows: Row[];
  open: OpenRecord;
}) {
  const { t, value } = useFormat();
  return (
    <ol className="timeline">
      {rows.map((row) => {
        const ref = String(row.decision_ref);
        return (
          <li key={ref}>
            <h3>
              <time>{value(row.recorded_at)}</time>
            </h3>
            <p>
              {value(row.ranker)} · {t("Strategy revision", "策略修订")}{" "}
              {value(row.strategy_version)}
            </p>
            <button
              className="link"
              onClick={() => open("decision_rounds", ref)}
            >
              {t("Compare candidates", "比较候选")} · {ref}
            </button>
          </li>
        );
      })}
    </ol>
  );
}

export function DecisionRound({ row, open }: { row: Row; open: OpenRecord }) {
  const { t, value } = useFormat();
  const candidates = Array.isArray(row.candidates)
    ? row.candidates.filter(isRow)
    : [];
  const comparison = candidates.map(
    ({ reason, lane, score_parts, ...candidate }) => {
      const parts = isRow(score_parts) ? score_parts : {};
      return {
        ...candidate,
        reason:
          typeof reason === "string" ? reason.replaceAll("_", " ") : reason,
        lane: typeof lane === "string" ? lane.replaceAll("_", " ") : lane,
        score_parts:
          ["D", "G", "U", "C"]
            .filter((key) => parts[key] != null)
            .map((key) => `${key} ${value(parts[key])}`)
            .join(" · ") || null,
      };
    },
  );
  return (
    <>
      <div className="meta">
        <span>
          {t("Decision", "决策")} <code>{value(row.decision_ref)}</code>
        </span>
        <time>{value(row.recorded_at)}</time>
      </div>
      <p>
        {value(row.ranker)} · {t("Strategy revision", "策略修订")}{" "}
        {value(row.strategy_version)}
        {" · "}
        {t("Cost unit", "成本单位")} {value(row.cost_unit)}
        {typeof row.strategy_ref === "string" && (
          <>
            {" · "}
            <button
              className="link"
              onClick={() =>
                open("methods", String(row.strategy_ref), "strategy")
              }
            >
              {t("Open frozen strategy version", "查看冻结策略版本")}
            </button>
          </>
        )}
      </p>
      <Grid
        caption={t("Authorized candidates in this round", "本轮获准候选")}
        rows={comparison}
        keys={[
          "question",
          "task_type",
          "outcome",
          "reason",
          "lane",
          "score",
          "score_parts",
          "estimated_cost",
        ]}
      />
      <Equivalent rows={candidates} />
    </>
  );
}
