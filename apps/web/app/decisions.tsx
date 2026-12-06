import { isRow, type Row } from "./data";
import { type OpenRecord } from "./methods";
import { Equivalent, Fields, Grid, useFormat } from "./presentation";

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
  return (
    <>
      <Fields
        row={{
          decision_ref: row.decision_ref,
          recorded_at: row.recorded_at,
          strategy_version: row.strategy_version,
          ranker: row.ranker,
          cost_unit: row.cost_unit,
        }}
      />
      {typeof row.strategy_ref === "string" && (
        <button
          className="link"
          onClick={() => open("methods", String(row.strategy_ref), "strategy")}
        >
          {t("Open frozen strategy version", "查看冻结策略版本")} ·{" "}
          {value(row.strategy_ref)}
        </button>
      )}
      <Grid
        caption={t("Authorized candidates in this round", "本轮获准候选")}
        rows={candidates}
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
