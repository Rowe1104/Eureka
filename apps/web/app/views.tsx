import { display, labels, type Row, type Screen } from "./data";

export function Fields({ row }: { row: Row }) {
  return (
    <table className="fields">
      <tbody>
        {Object.entries(row).map(([k, v]) => (
          <tr key={k}>
            <th scope="row">{labels[k] ?? k}</th>
            <td>{display(v)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

const columns = {
  budget: [
    "unit_ref",
    "limit",
    "spent",
    "held",
    "unknown_held",
    "window_ref",
    "account_ref",
    "scope_ref",
  ],
  diagnostics: ["kind", "task_ref", "recorded_at", "detail"],
};
function Coverage({ rows }: { rows: Row[] }) {
  const groups = new Map<string, { title: string; cells: Map<string, Row> }>();
  const windows = new Set<string>();
  for (const row of rows) {
    const dimensions = [
      row.goal_id,
      row.subject_config,
      row.subject_version,
      row.task_family,
    ];
    const key = JSON.stringify(dimensions),
      window = display(row.window_key);
    const group = groups.get(key) ?? {
      title: dimensions.map(display).join(" · "),
      cells: new Map<string, Row>(),
    };
    group.cells.set(window, row);
    groups.set(key, group);
    windows.add(window);
  }
  return (
    <div className="scroll">
      <table>
        <caption>本页授权窗口</caption>
        <thead>
          <tr>
            <th scope="col">目标 · 配置 · 版本 · 任务族</th>
            {Array.from(windows, (w) => (
              <th key={w} scope="col">
                {w}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {Array.from(groups, ([key, group]) => (
            <tr key={key}>
              <th scope="row">{group.title}</th>
              {Array.from(windows, (w) => {
                const cell = group.cells.get(w);
                return (
                  <td key={w}>
                    {cell ? (
                      <>
                        <strong>{display(cell.status)}</strong>
                        <br />
                        观测 {display(cell.observations)}
                      </>
                    ) : (
                      "本页无记录"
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
function Grid({ rows, keys }: { rows: Row[]; keys: string[] }) {
  return (
    <div className="scroll">
      <table>
        <thead>
          <tr>
            {keys.map((k) => (
              <th scope="col" key={k}>
                {labels[k] ?? k}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              {keys.map((k) => (
                <td key={k}>{display(r[k])}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
export function View({
  screen,
  rows,
  open,
}: {
  screen: Screen;
  rows: Row[];
  open: (view: "task" | "record", ref: string) => void;
}) {
  if (rows.length === 0)
    return (
      <p role="status" className="notice">
        当前授权范围内无记录。
      </p>
    );
  const recordButton = (ref: unknown) =>
    typeof ref === "string" && (
      <button className="link" onClick={() => open("record", ref)}>
        {ref}
      </button>
    );
  if (screen === "timeline" || screen === "tasks")
    return (
      <ol className="timeline">
        {rows.map((r, i) => (
          <li key={i}>
            <div className="eyebrow">
              {display(r.kind ?? r.task_type)} ·{" "}
              {display(r.recorded_at ?? r.state)}
            </div>
            <h3>{display(r.summary ?? r.question)}</h3>
            <p>
              {screen === "timeline" ? (
                recordButton(r.version_ref)
              ) : (
                <button
                  className="link"
                  onClick={() => open("task", String(r.task_id))}
                >
                  查看任务详情
                </button>
              )}
            </p>
            {r.assessment != null && (
              <p>
                {display(r.assessment)} · 独立单位{" "}
                {display(r.independent_units)} · 后续问题{" "}
                {display(r.next_question)}
              </p>
            )}
            {(r.publication_state != null || r.retracted_at != null) && (
              <strong>{display(r.publication_state ?? r.retracted_at)}</strong>
            )}
          </li>
        ))}
      </ol>
    );
  if (screen === "evidence")
    return (
      <ul className="relations">
        {rows.map((r, i) => (
          <li key={i}>
            <span className="eyebrow">
              {display(r.kind)} · {display(r.item_type)}
            </span>
            <div>
              {recordButton(r.source_ref)}{" "}
              {r.target_ref != null && <> → {recordButton(r.target_ref)}</>}
            </div>
            {r.summary != null && <p>{display(r.summary)}</p>}
            {r.retracted_at != null && (
              <strong>已撤回 {display(r.retracted_at)}</strong>
            )}
          </li>
        ))}
      </ul>
    );
  if (screen === "operations") {
    const r = rows[0];
    const watermark = String(r.projection_ref).match(
      /^task-events:(\d+)\/(\d+)$/,
    );
    return (
      <>
        <div className="metrics">
          {[
            "ready_count",
            "oldest_ready_seconds",
            "pending_validation_count",
          ].map((k) => (
            <div key={k}>
              <span>{labels[k]}</span>
              <strong>{display(r[k])}</strong>
            </div>
          ))}
        </div>
        <p className="notice">
          {watermark && watermark[1] !== watermark[2]
            ? "事件投影滞后"
            : "事件投影水位"}{" "}
          · {display(r.projection_ref)}
        </p>
        <Fields
          row={{ open_gap_refs: r.open_gap_refs, stop_reasons: r.stop_reasons }}
        />
      </>
    );
  }
  if (screen === "coverage") return <Coverage rows={rows} />;
  if (screen === "diagnostics" || screen === "budget")
    return <Grid keys={columns[screen]} rows={rows} />;
  return null;
}
export function Equivalent({ rows }: { rows: Row[] }) {
  return (
    <details className="equivalent">
      <summary>等价数据表 · 本页 {rows.length} 条</summary>
      <Grid
        rows={rows}
        keys={Array.from(new Set(rows.flatMap((r) => Object.keys(r))))}
      />
    </details>
  );
}
