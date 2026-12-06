import { isRow, type Row } from "./data";
import { Fields, Grid, useFormat } from "./presentation";

export type RecordPosition =
  | { view: "task" | "record" | "knowledge" | "decision_rounds"; ref: string }
  | { view: "methods"; ref: string; kind: string };
export type OpenRecord = (
  ...target:
    | ["task" | "record" | "knowledge" | "decision_rounds", string]
    | ["methods", string, string]
) => void;

const kinds: Record<string, [string, string]> = {
  research_protocol: ["Research protocol", "研究协议"],
  confirmation_protocol: ["Confirmation protocol", "确认协议"],
  configured_method: ["Configured method", "已配置方法"],
  method_candidate: ["Method version", "候选方法版本"],
  strategy: ["Decision strategy", "决策策略"],
};

export function MethodCatalog({
  rows,
  open,
}: {
  rows: Row[];
  open: OpenRecord;
}) {
  const { value, t } = useFormat();
  return (
    <ol className="timeline">
      {rows.map(
        ({
          kind,
          label,
          protocol_ref,
          version_ref,
          version,
          state,
          current_policy,
        }) => {
          const group = kinds[String(kind)];
          return (
            <li key={String(kind) + ":" + String(version_ref)}>
              <div className="eyebrow">
                {group ? t(...group) : value(kind)} · {value(state)}
              </div>
              <h3>{value(label ?? protocol_ref)}</h3>
              {version != null && (
                <p>
                  {t("Revision", "修订")} {value(version)}
                </p>
              )}
              {current_policy === false && (
                <p>{t("Earlier policy", "先前策略")}</p>
              )}
              <button
                className="link"
                onClick={() =>
                  open("methods", String(version_ref), String(kind))
                }
              >
                {t("Open version", "查看版本")} · {value(version_ref)}
              </button>
            </li>
          );
        },
      )}
    </ol>
  );
}

export function MethodVersion({ row, open }: { row: Row; open: OpenRecord }) {
  const { t } = useFormat();
  const { trials, history, source_versions: sources } = row;
  const fields = Object.fromEntries(
    Object.entries(row).filter(
      ([key]) =>
        ![
          "trials",
          "history",
          "source_versions",
          "as_of",
          "snapshot_ref",
          "project_id",
        ].includes(key),
    ),
  );
  const group = kinds[String(fields.kind)];
  return (
    <>
      <Fields row={group ? { ...fields, kind: t(...group) } : fields} />
      {Array.isArray(sources) && (
        <section>
          <h3>{t("Source versions", "来源版本")}</h3>
          {sources.filter(isRow).map((source) => (
            <div key={String(source.id)}>
              <Fields row={source} />
              <button
                className="link"
                onClick={() => open("record", String(source.id))}
              >
                {t("Open exact source", "查看精确来源")}
              </button>
            </div>
          ))}
        </section>
      )}
      {typeof row.baseline_ref === "string" && (
        <button
          className="link"
          onClick={() => open("methods", String(row.baseline_ref), "strategy")}
        >
          {t("Open baseline version", "查看基线版本")}
        </button>
      )}
      {Array.isArray(trials) && (
        <section>
          <h3>{t("Recorded trials", "已记录的试验")}</h3>
          {trials.length ? (
            trials.filter(isRow).map(({ comparison, ...trial }, i) => (
              <div key={i}>
                <Fields row={trial} />
                {typeof trial.snapshot_ref === "string" && (
                  <button
                    className="link"
                    onClick={() => open("record", String(trial.snapshot_ref))}
                  >
                    {t("Open frozen snapshot", "查看冻结快照")}
                  </button>
                )}
                {Array.isArray(comparison) && (
                  <Grid
                    caption={t("Paired comparison results", "配对对照结果")}
                    rows={comparison.filter(isRow)}
                    keys={[
                      "split",
                      "scenario",
                      "baseline",
                      "candidate",
                      "fifo",
                      "delta",
                      "frozen_case",
                    ]}
                  />
                )}
              </div>
            ))
          ) : (
            <p>{t("No trial records", "暂无试验记录")}</p>
          )}
        </section>
      )}
      {Array.isArray(history) && (
        <section>
          <h3>{t("Approval and activation history", "审批与激活历史")}</h3>
          {history.length ? (
            <Grid
              caption={t("Recorded decisions", "已记录的决定")}
              rows={history.filter(isRow)}
              keys={Array.from(
                new Set(history.filter(isRow).flatMap(Object.keys)),
              )}
            />
          ) : (
            <p>{t("No history records", "暂无历史记录")}</p>
          )}
        </section>
      )}
    </>
  );
}
