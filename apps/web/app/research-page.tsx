import { useEffect, useRef, useState } from "react";
import { rowsFor, type Row, type Screen } from "./data";
import { DecisionRound } from "./decisions";
import { useEssence } from "./essence";
import {
  KnowledgeResults,
  KnowledgeReuse,
  KnowledgeSearch,
  type KnowledgeFilters,
} from "./knowledge";
import { failure, message, type RequestView, WorkspaceError } from "./messages";
import { Equivalent, Fields } from "./presentation";
import { MethodVersion, type OpenRecord, type RecordPosition } from "./methods";
import { View } from "./views";

export type Position = {
  cursor: string;
  record: RecordPosition | null;
  returnRecord?: RecordPosition;
  filters?: KnowledgeFilters;
  history?: { snapshot: string; previous: string[] };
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
    { cursor, record, returnRecord, filters, history } = position,
    historyView =
      screen === "timeline" ||
      screen === "evidence" ||
      screen === "decision_rounds",
    [refresh, reload] = useState(0),
    [historyReset, setHistoryReset] = useState(false),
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
        if (controller.signal.aborted) return;
        // The first page has no signed cursor, so verify its snapshot explicitly.
        if (!record && history && data.snapshot_ref !== history.snapshot)
          throw new WorkspaceError("VERSION_CONFLICT");
        const rows = record ? [data] : rowsFor(screen, data);
        setResult({ data, rows });
      })
      .catch((e) => {
        if (controller.signal.aborted) return;
        const err = failure(e);
        if (!record && history && err.code === "VERSION_CONFLICT") {
          setHistoryReset(true);
          move({ cursor: "", record: null });
        } else setError(err);
      });
    return () => {
      controller.abort();
    };
  }, [request, screen, record, cursor, filters, history, refresh, move]);
  useEffect(() => {
    if (result && record) {
      returnFocus.current = false;
      detailHeading.current?.focus();
    } else if (result && returnFocus.current) {
      tools.current?.focus();
      returnFocus.current = false;
    }
  }, [result, record]);
  function navigate(next: Position) {
    active.current?.abort();
    setHistoryReset(false);
    setError(null);
    setResult(null);
    move(next);
    reload((x) => x + 1);
  }
  const data = result?.data,
    pageHistory =
      history ??
      (historyView && !record && typeof data?.snapshot_ref === "string"
        ? { snapshot: data.snapshot_ref, previous: [] }
        : undefined),
    nextCursor =
      typeof data?.next_cursor === "string" ? data.next_cursor : undefined;
  const open: OpenRecord = (...[view, ref, kind]) =>
    navigate({
      ...position,
      history: pageHistory,
      record: view === "methods" ? { view, ref, kind } : { view, ref },
      returnRecord: record?.view === "decision_rounds" ? record : returnRecord,
    });
  function turnPage(nextCursor: string, previous: string[]) {
    if (!pageHistory) return;
    returnFocus.current = true;
    navigate({
      cursor: nextCursor,
      record: null,
      history: { ...pageHistory, previous },
    });
  }
  return (
    <>
      <div className="tools">
        <button
          ref={tools}
          onClick={() => {
            returnFocus.current = !!record;
            navigate(
              record
                ? {
                    ...position,
                    record: returnRecord ?? null,
                    returnRecord: undefined,
                  }
                : { cursor: "", record: null, filters },
            );
          }}
        >
          {returnRecord
            ? t("Back to round", "返回本轮")
            : record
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
      {historyReset && !error && (
        <p role="status">
          {t(
            "The authorized snapshot changed. Paging restarted from the first page.",
            "授权快照已变更，已从首页重新分页。",
          )}
        </p>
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
                    : record.view === "decision_rounds"
                      ? t("Decision comparison", "决策比较")
                      : record.view === "knowledge"
                        ? t("Exact knowledge revision", "精确知识修订")
                        : t("Authorized record", "授权记录")}
              </h2>
              {record.view === "knowledge" && (
                <KnowledgeReuse row={result.data} />
              )}
              {record.view === "methods" ? (
                <MethodVersion row={result.data} open={open} />
              ) : record.view === "decision_rounds" ? (
                <DecisionRound row={result.data} open={open} />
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
              {pageHistory &&
                (pageHistory.previous.length > 0 || nextCursor) && (
                  <nav
                    className="tools"
                    aria-label={t("History pages", "历史分页")}
                  >
                    <span>
                      {t("Page", "页码")} {pageHistory.previous.length + 1}
                    </span>
                    {pageHistory.previous.length > 0 && (
                      <button
                        onClick={() =>
                          turnPage(
                            pageHistory.previous[
                              pageHistory.previous.length - 1
                            ],
                            pageHistory.previous.slice(0, -1),
                          )
                        }
                      >
                        ← {t("Previous page", "上一页")}
                      </button>
                    )}
                    {nextCursor && (
                      <button
                        onClick={() =>
                          turnPage(nextCursor, [
                            ...pageHistory.previous,
                            cursor,
                          ])
                        }
                      >
                        {t("Next page", "下一页")} →
                      </button>
                    )}
                  </nav>
                )}
              {screen === "knowledge" ? (
                <KnowledgeResults rows={result.rows} open={open} />
              ) : (
                <View screen={screen} rows={result.rows} open={open} />
              )}
              <Equivalent rows={result.rows} />
              {!pageHistory && nextCursor && (
                <button
                  className="outline"
                  onClick={() =>
                    navigate({
                      cursor: nextCursor,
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
