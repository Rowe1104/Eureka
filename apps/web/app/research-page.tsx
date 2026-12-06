import { useEffect, useRef, useState } from "react";
import { rowsFor, type Row, type Screen } from "./data";
import { useEssence } from "./essence";
import {
  KnowledgeResults,
  KnowledgeReuse,
  KnowledgeSearch,
  type KnowledgeFilters,
} from "./knowledge";
import {
  failure,
  message,
  type RequestView,
  type WorkspaceError,
} from "./messages";
import { Equivalent, Fields } from "./presentation";
import { MethodVersion, type OpenRecord, type RecordPosition } from "./methods";
import { View } from "./views";

export type Position = {
  cursor: string;
  record: RecordPosition | null;
  filters?: KnowledgeFilters;
};
export function ResearchPage({
  screen,
  request,
  position,
  move,
}: {
  screen: Screen;
  request: RequestView;
  position: Position;
  move: (pos: Position) => void;
}) {
  const { t } = useEssence(),
    { cursor, record, filters } = position,
    [refresh, reload] = useState(0),
    [reference, setReference] = useState(""),
    [result, setResult] = useState<{ data: Row; rows: Row[] } | null>(null),
    [error, setError] = useState<WorkspaceError | null>(null);
  const active = useRef<AbortController>(null),
    detailHeading = useRef<HTMLHeadingElement>(null),
    returnFocus = useRef(false),
    tools = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    request(
      record?.view ?? screen,
      record
        ? {
            ref: record.ref,
            ...(record.view === "methods" && { kind: record.kind }),
          }
        : { cursor, ...filters },
      controller.signal,
    )
      .then((data) => {
        const rows = record ? [data] : rowsFor(screen, data);
        if (!controller.signal.aborted) setResult({ data, rows });
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(failure(e));
      });
    return () => {
      controller.abort();
    };
  }, [request, screen, record, cursor, filters, refresh]);
  useEffect(() => {
    if (result && record) detailHeading.current?.focus();
    else if (result && returnFocus.current) {
      tools.current?.focus();
      returnFocus.current = false;
    }
  }, [result, record]);
  function navigate(next: Position) {
    active.current?.abort();
    setError(null);
    setResult(null);
    move(next);
    reload((x) => x + 1);
  }
  const open: OpenRecord = (...[view, ref, kind]) =>
    navigate({
      cursor,
      filters,
      record: view === "methods" ? { view, ref, kind } : { view, ref },
    });
  const data = result?.data;
  return (
    <>
      <div className="tools">
        <button
          ref={tools}
          onClick={() => {
            returnFocus.current = !!record;
            navigate({ cursor: record ? cursor : "", record: null, filters });
          }}
        >
          {record
            ? t("Back to this page", "返回本页列表")
            : t("Refresh to latest", "刷新到最新")}
        </button>
        {screen === "evidence" && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              open("record", reference);
            }}
          >
            <label>
              {t("Record / receipt reference", "记录 / 回执引用")}
              <input
                name="reference"
                required
                value={reference}
                onChange={(e) => setReference(e.target.value)}
              />
            </label>
            <button>{t("Look up record", "查询记录")}</button>
          </form>
        )}
      </div>
      {screen === "knowledge" && !record && (
        <KnowledgeSearch
          filters={filters}
          search={(next) =>
            navigate({ cursor: "", record: null, filters: next })
          }
          history={(ref) => open("knowledge", ref)}
        />
      )}
      {error ? (
        <p role="alert">{message(error, t)}</p>
      ) : !result ? (
        <p role="status">
          {t("Reading authorized data…", "正在读取授权数据…")}
        </p>
      ) : (
        <>
          {data &&
            (typeof data.as_of === "string" ||
              typeof data.snapshot_ref === "string") && (
              <div className="meta">
                {typeof data.as_of === "string" && (
                  <span>
                    {t("As of", "数据时间")} <time>{data.as_of}</time>
                  </span>
                )}
                {typeof data.total === "number" && (
                  <span>
                    {t("Authorized records", "授权记录")} {data.total}
                  </span>
                )}
                {typeof data.snapshot_ref === "string" && (
                  <span>
                    {t("Snapshot", "快照")} <code>{data.snapshot_ref}</code>
                  </span>
                )}
              </div>
            )}
          {record ? (
            <>
              <h2 ref={detailHeading} tabIndex={-1}>
                {record.view === "task"
                  ? t("Task details", "任务详情")
                  : record.view === "methods"
                    ? t("Exact version", "精确版本")
                    : record.view === "knowledge"
                      ? t("Exact knowledge revision", "精确知识修订")
                      : t("Authorized record", "授权记录")}
              </h2>
              {record.view === "knowledge" && (
                <KnowledgeReuse row={result.data} />
              )}
              {record.view === "methods" ? (
                <MethodVersion row={result.data} open={open} />
              ) : (
                <Fields row={result.data} />
              )}
              {Array.isArray(result.data.source_refs) &&
                result.data.source_refs.map(
                  (ref) =>
                    typeof ref === "string" && (
                      <div key={ref}>
                        <button
                          className="link"
                          onClick={() => open("record", ref)}
                        >
                          {t("Open exact source", "查看精确来源")} · {ref}
                        </button>
                      </div>
                    ),
                )}
            </>
          ) : (
            <>
              {screen === "knowledge" ? (
                <KnowledgeResults rows={result.rows} open={open} />
              ) : (
                <View screen={screen} rows={result.rows} open={open} />
              )}
              <Equivalent rows={result.rows} />
              {typeof data?.next_cursor === "string" && (
                <button
                  className="outline"
                  onClick={() =>
                    navigate({
                      cursor: String(data.next_cursor),
                      record: null,
                      filters,
                    })
                  }
                >
                  {t("Next page", "下一页")} →
                </button>
              )}
            </>
          )}
        </>
      )}
    </>
  );
}
