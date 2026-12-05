import { useId, useState } from "react";
import { type Row } from "./data";
import { Fields, useFormat } from "./presentation";

export function Evidence({
  rows,
  open,
}: {
  rows: Row[];
  open: (ref: string) => void;
}) {
  const { t, value } = useFormat(),
    id = useId(),
    [graph, setGraph] = useState(true),
    [selected, select] = useState<string>(""),
    [scale, zoom] = useState(1);
  const nodes = new Map<string, Row>(),
    edges = rows.filter(
      (row) =>
        typeof row.source_ref === "string" &&
        typeof row.target_ref === "string",
    );
  for (const row of rows) {
    if (row.item_type === "node" && typeof row.source_ref === "string")
      nodes.set(row.source_ref, row);
  }
  const refs = Array.from(
    new Set([
      ...nodes.keys(),
      ...edges.flatMap((e) => [String(e.source_ref), String(e.target_ref)]),
    ]),
  );
  const width = 640,
    height = Math.max(330, refs.length * 26);
  const positions = new Map(
    refs.map((ref, i) => {
      const a = (i * 2 * Math.PI) / refs.length - Math.PI / 2;
      return [
        ref,
        {
          x: width / 2 + Math.cos(a) * width * 0.38,
          y: height / 2 + Math.sin(a) * height * 0.38,
        },
      ];
    }),
  );
  const selection = selected || refs[0],
    record = nodes.get(selection);
  function pick(ref: string) {
    select(ref);
  }
  return (
    <>
      <div
        className="switcher"
        aria-label={t("Evidence display", "证据展示方式")}
      >
        <button aria-pressed={graph} onClick={() => setGraph(true)}>
          {t("Graph", "图谱")}
        </button>
        <button aria-pressed={!graph} onClick={() => setGraph(false)}>
          {t("Relationships", "关系列表")}
        </button>
      </div>
      <div className="split">
        <div>
          {graph ? (
            <>
              <div className="graph-controls">
                <span>
                  {t("Directed relationships on this page", "本页有向关系")}
                </span>
                <button
                  aria-label={t("Zoom in", "放大")}
                  disabled={scale >= 2}
                  onClick={() => zoom(Math.min(2, scale + 0.25))}
                >
                  ＋
                </button>
                <button
                  aria-label={t("Zoom out", "缩小")}
                  disabled={scale <= 0.75}
                  onClick={() => zoom(Math.max(0.75, scale - 0.25))}
                >
                  −
                </button>
                <button onClick={() => zoom(1)}>{t("Reset", "复位")}</button>
              </div>
              <div
                className="scroll graph"
                tabIndex={0}
                role="region"
                aria-label={t("Evidence graph", "证据图谱")}
              >
                <svg
                  role="group"
                  aria-label={t(
                    "Select a version to inspect its sources",
                    "选择版本以查看来源",
                  )}
                  viewBox={`0 0 ${width} ${height}`}
                  style={{ width: scale * 100 + "%", minWidth: 430 * scale }}
                >
                  <defs>
                    <marker
                      id={id}
                      viewBox="0 0 10 10"
                      refX="9"
                      refY="5"
                      markerWidth="7"
                      markerHeight="7"
                      orient="auto-start-reverse"
                    >
                      <path d="M0 0L10 5L0 10Z" fill="currentColor" />
                    </marker>
                  </defs>
                  {edges.map((e, i) => {
                    const a = positions.get(String(e.source_ref)),
                      b = positions.get(String(e.target_ref));
                    if (!a || !b) return null;
                    const dx = b.x - a.x,
                      dy = b.y - a.y,
                      len = Math.hypot(dx, dy) || 1;
                    return (
                      <g
                        key={i}
                        className={
                          e.source_ref === selection ||
                          e.target_ref === selection
                            ? "edge active"
                            : "edge"
                        }
                      >
                        <line
                          x1={a.x}
                          y1={a.y}
                          x2={b.x - (10 * dx) / len}
                          y2={b.y - (10 * dy) / len}
                          markerEnd={`url(#${id})`}
                        />
                        <title>
                          {value(e.kind)} · {value(e.source_ref)} →{" "}
                          {value(e.target_ref)}
                        </title>
                      </g>
                    );
                  })}
                  {refs.map((ref, i) => {
                    const pos = positions.get(ref);
                    return (
                      pos && (
                        <g
                          key={ref}
                          tabIndex={0}
                          role="button"
                          aria-label={ref}
                          aria-pressed={selection === ref}
                          className="graph-node"
                          onClick={() => pick(ref)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              pick(ref);
                            }
                          }}
                        >
                          <circle
                            cx={pos.x}
                            cy={pos.y}
                            r={selection === ref ? 9 : 6}
                          />
                          <text x={pos.x} y={pos.y + 23} textAnchor="middle">
                            {nodes.get(ref)?.kind
                              ? String(nodes.get(ref)?.kind)
                              : t("Endpoint", "端点")}{" "}
                            · {i + 1}
                          </text>
                        </g>
                      )
                    );
                  })}
                </svg>
              </div>
            </>
          ) : (
            <ul className="relations">
              {rows.map((r, i) => (
                <li key={i}>
                  <span className="eyebrow">
                    {value(r.item_type)} · {value(r.kind)}
                  </span>
                  <div>
                    {[r.source_ref, r.target_ref]
                      .filter((v): v is string => typeof v === "string")
                      .map((ref, j) => (
                        <span key={j}>
                          {j > 0 ? " → " : ""}
                          <button className="link" onClick={() => pick(ref)}>
                            {ref}
                          </button>
                        </span>
                      ))}
                  </div>
                  {r.retracted_at != null && (
                    <strong>
                      {t("Retracted", "已撤回")} {value(r.retracted_at)}
                    </strong>
                  )}
                </li>
              ))}
            </ul>
          )}
        </div>
        {selection && (
          <aside className="detail">
            <h3>{t("Selected version", "选中版本")}</h3>
            <Fields row={record ?? { ref: selection }} />
            <button className="link" onClick={() => open(selection)}>
              {t("Open exact record", "查看精确记录")} →
            </button>
            {edges
              .filter(
                (e) => e.source_ref === selection || e.target_ref === selection,
              )
              .map((e, i) => (
                <div className="row" key={i}>
                  <small>{value(e.kind)}</small>
                  <div>
                    {value(e.source_ref)} → {value(e.target_ref)}
                  </div>
                </div>
              ))}
          </aside>
        )}
      </div>
    </>
  );
}
