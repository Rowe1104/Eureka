import { useEffect, useState } from "react";
import { isRow, type Row } from "./data";
import { useEssence } from "./essence";
import { failure, message, WorkspaceError, type RequestView } from "./messages";
import { Grid } from "./presentation";

const columns = ["occurred_at", "event_type", "version_ref", "event_ref"];
const retryMs = 5_000;
const authorizationErrors = new Set([
  "INVALID_CREDENTIAL",
  "PROJECT_PAUSED",
  "REVOKED",
  "SCOPE_DENIED",
  "VERSION_CONFLICT",
]);

export function ResearchEvents({
  project,
  authorization,
  request,
  leave,
}: {
  project: string;
  authorization: string;
  request: RequestView;
  leave: (reason: WorkspaceError) => void;
}) {
  const { t } = useEssence();
  const [snapshot, setSnapshot] = useState<{
    rows: Row[];
    asOf: string;
  } | null>(null);
  const [error, setError] = useState<WorkspaceError | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let cursor = "";
    let timer: ReturnType<typeof setTimeout>;
    let rows: Row[] = [];
    async function poll() {
      let delay = retryMs;
      try {
        const data = await request("events", { cursor }, signal);
        if (signal.aborted) return;
        if (
          data.project_id !== project ||
          data.event_authorization !== authorization
        )
          throw new WorkspaceError("REVOKED");
        const {
          items,
          as_of: asOf,
          cursor: next,
          reset,
          has_more: more,
        } = data;
        if (
          typeof asOf !== "string" ||
          typeof next !== "string" ||
          !next ||
          typeof reset !== "boolean" ||
          typeof more !== "boolean" ||
          !Array.isArray(items) ||
          !items.every(
            (item) =>
              isRow(item) &&
              columns.every((column) => typeof item[column] === "string"),
          )
        )
          throw new WorkspaceError("INVALID_RESPONSE");
        if (reset) rows = [];
        if (items.length) rows = [...items.reverse(), ...rows];
        setSnapshot({ rows, asOf });
        setError(null);
        cursor = next;
        if (more) delay = 0;
      } catch (e) {
        if (signal.aborted) return;
        const err = failure(e);
        if (authorizationErrors.has(err.code)) {
          controller.abort();
          leave(err);
          return;
        }
        setError(err);
      }
      if (!signal.aborted) timer = setTimeout(poll, delay);
    }
    void poll();
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [authorization, leave, project, request]);

  return (
    <>
      {error && <p role="alert">{message(error, t)}</p>}
      {snapshot ? (
        <>
          <div className="meta">
            <span>
              {t("Last checked", "上次检查")} <time>{snapshot.asOf}</time>
            </span>
          </div>
          {snapshot.rows.length ? (
            <Grid
              rows={snapshot.rows}
              keys={columns}
              caption={t("Authorized research events", "授权科研事件")}
            />
          ) : (
            <p role="status">
              {t("No research events yet.", "暂无科研事件。")}
            </p>
          )}
        </>
      ) : (
        !error && (
          <p role="status">
            {t("Reading authorized data…", "正在读取授权数据…")}
          </p>
        )
      )}
    </>
  );
}
