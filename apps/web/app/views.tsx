import { useState } from "react";
import { isRow, type Row, type Screen } from "./data";
import { DecisionRounds } from "./decisions";
import { Evidence } from "./evidence";
import { Grid, Fields, useFormat } from "./presentation";
import { MethodCatalog, type OpenRecord } from "./methods";
export { Fields } from "./presentation";
function Coverage({ rows }: { rows: Row[] }) {
  const { t, value } = useFormat(),
    groups = new Map<string, { title: string; cells: Map<string, Row> }>(),
    windows = new Set<string>();
  for (const row of rows) {
    const dims = [
        row.goal_id,
        row.subject_config,
        row.subject_version,
        row.task_family,
      ],
      key = JSON.stringify(dims),
      win = String(row.window_key);
    const group = groups.get(key) ?? {
      title: dims.map(value).join(" · "),
      cells: new Map<string, Row>(),
    };
    group.cells.set(win, row);
    groups.set(key, group);
    windows.add(win);
  }
  return (
    <div
      className="scroll"
      role="region"
      aria-label={t("Coverage matrix", "覆盖矩阵")}
      tabIndex={0}
    >
      <table>
        <caption>
          {t("Authorized windows on this page", "本页授权窗口")}
        </caption>
        <thead>
          <tr>
            <th scope="col">
              {t(
                "Goal · configuration · version · task family",
                "目标 · 配置 · 版本 · 任务族",
              )}
            </th>
            {Array.from(windows, (k) => (
              <th scope="col" key={k}>
                {k}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {Array.from(groups, ([key, g]) => (
            <tr key={key}>
              <th scope="row">{g.title}</th>
              {Array.from(windows, (k) => {
                const cell = g.cells.get(k);
                return (
                  <td key={k}>
                    {cell ? (
                      <>
                        <strong>{value(cell.status)}</strong>
                        <br />
                        {t("Registered observations", "已登记观测")}{" "}
                        {value(cell.observations)}
                      </>
                    ) : (
                      t("No record on this page", "本页无记录")
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
function Budget({ rows }: { rows: Row[] }) {
  const { t, value } = useFormat(),
    [ref, setRef] = useState<string | null>(null),
    selected = rows.find((r) => r.account_ref === ref);
  const units = Array.from(new Set(rows.map((r) => String(r.unit_ref))));
  return (
    <>
      <p>
        {t(
          "UNKNOWN is included in held. Quantities are shown per account and unit.",
          "UNKNOWN 已计入占用。数量按账户与单位分别显示。",
        )}
      </p>
      {units.map((unit) => (
        <section key={unit}>
          <h3>{unit}</h3>
          <Grid
            caption={t("Account balances", "账户余额")}
            keys={[
              "account_ref",
              "limit",
              "spent",
              "held",
              "unknown_held",
              "window_ref",
              "scope_ref",
            ]}
            rows={rows.filter((r) => r.unit_ref === unit)}
          />
        </section>
      ))}
      <label>
        {t("Inspect account", "查看账户详情")}
        <select
          value={selected?.account_ref ? String(selected.account_ref) : ""}
          onChange={(e) => setRef(e.target.value)}
        >
          <option value="">{t("Select an account", "选择账户")}</option>
          {rows.map((r) => (
            <option key={String(r.account_ref)} value={String(r.account_ref)}>
              {value(r.unit_ref)} · {value(r.account_ref)}
            </option>
          ))}
        </select>
      </label>
      {selected && (
        <aside className="detail">
          <Fields row={selected} />
        </aside>
      )}
    </>
  );
}
export function View({
  screen,
  rows,
  open,
}: {
  screen: Screen;
  rows: Row[];
  open: OpenRecord;
}) {
  const { field, value, t } = useFormat();
  if (!rows.length)
    return (
      <p role="status" className="notice">
        {t(
          "No records within your authorized scope.",
          "当前授权范围内无记录。",
        )}
      </p>
    );
  if (screen === "evidence")
    return <Evidence rows={rows} open={(ref) => open("record", ref)} />;
  if (screen === "methods") return <MethodCatalog rows={rows} open={open} />;
  if (screen === "decision_rounds")
    return <DecisionRounds rows={rows} open={open} />;
  if (screen === "coverage") return <Coverage rows={rows} />;
  if (screen === "budget") return <Budget rows={rows} />;
  if (screen === "goals")
    return (
      <ol className="timeline">
        {rows.map((row) => (
          <li key={String(row.goal_id)}>
            <h3>{value(row.question)}</h3>
            <Fields
              row={{ goal_id: row.goal_id, recorded_at: row.recorded_at }}
            />
          </li>
        ))}
      </ol>
    );
  if (screen === "decisions")
    return (
      <ol className="timeline">
        {rows.map((row) => (
          <li key={String(row.intent_ref)}>
            <div className="eyebrow">{value(row.task_type)}</div>
            <h3>{value(row.question)}</h3>
            <p>{value(row.proposal_reason)}</p>
            <Fields
              row={{
                compilation_status: row.compilation_status,
                outcome: row.outcome,
                reason: row.reason,
                estimated_cost: row.estimated_cost,
                cost_unit: row.cost_unit,
                ranker: row.ranker,
                lane: row.lane,
                score: row.score,
                task_state: row.task_state,
                decision_ref: row.decision_ref,
                strategy_ref: row.strategy_ref,
              }}
            />
            {typeof row.basis_ref === "string" && (
              <div>
                <button
                  className="link"
                  onClick={() => open("record", String(row.basis_ref))}
                >
                  {t("Open triggering observation", "查看触发观测")} ·{" "}
                  {row.basis_ref}
                </button>
              </div>
            )}
            {Array.isArray(row.source_versions) &&
              row.source_versions.filter(isRow).map(
                (source) =>
                  typeof source.id === "string" && (
                    <div key={source.id}>
                      <button
                        className="link"
                        onClick={() => open("record", String(source.id))}
                      >
                        {t("Open exact source", "查看精确来源")} · {source.id}
                      </button>
                    </div>
                  ),
              )}
          </li>
        ))}
      </ol>
    );
  if (screen === "diagnostics")
    return (
      <Grid
        keys={["kind", "task_ref", "recorded_at", "detail"]}
        rows={rows}
        caption={t(
          "Task events, decisions and run accounts",
          "任务事件、许可与运行账户",
        )}
      />
    );
  if (screen === "operations") {
    const r = rows[0],
      mark = String(r.projection_ref).match(/^task-events:(\d+)\/(\d+)$/);
    return (
      <>
        <div className="metrics">
          {[
            "ready_count",
            "oldest_ready_seconds",
            "pending_validation_count",
          ].map((k) => (
            <div key={k}>
              <span>
                {field(k)}
                {k === "oldest_ready_seconds" ? t(" (seconds)", "") : ""}
              </span>
              <strong>{value(r[k])}</strong>
            </div>
          ))}
        </div>
        <p className="notice">
          {mark && mark[1] !== mark[2]
            ? t("Event projection is behind", "事件投影滞后")
            : t("Event projection watermark", "事件投影水位")}{" "}
          · {value(r.projection_ref)}
        </p>
        <Fields
          row={{ open_gap_refs: r.open_gap_refs, stop_reasons: r.stop_reasons }}
        />
      </>
    );
  }
  return (
    <ol className="timeline">
      {rows.map((r, i) => (
        <li key={i}>
          <div className="eyebrow">
            {value(r.kind ?? r.task_type)} · {value(r.recorded_at ?? r.state)}
          </div>
          <h3>{value(r.summary ?? r.question)}</h3>
          {[
            "alternative",
            "assessment",
            "disposition",
            "independent_units",
            "effective_denominator",
            "planned_denominator",
            "incomparable_count",
            "cost_units",
            "next_question",
            "publication_state",
            "retracted_at",
          ]
            .filter((k) => r[k] != null)
            .map((k) => (
              <p key={k}>
                {field(k)} · {value(r[k])}
              </p>
            ))}
          {typeof r.version_ref === "string" ? (
            <button
              className="link"
              onClick={() => open("record", String(r.version_ref))}
            >
              {r.version_ref}
            </button>
          ) : (
            typeof r.task_id === "string" && (
              <button
                className="link"
                onClick={() => open("task", String(r.task_id))}
              >
                {t("View task details", "查看任务详情")} →
              </button>
            )
          )}
        </li>
      ))}
    </ol>
  );
}
