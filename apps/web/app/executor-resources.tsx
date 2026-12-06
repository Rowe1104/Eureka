"use client";

import { useEffect, useState, type FormEvent } from "react";
import { isRow, type Row } from "./data";
import { useEssence } from "./essence";
import { failure, message, WorkspaceError, type RequestView } from "./messages";

type Resource = {
  ref: string;
  consent_version: string;
  version: string;
  kind: string;
  online: boolean;
  disabled: boolean;
  admission_enabled: boolean;
  runtime_ceiling: number | null;
  runtime_limit: number | null;
  unit_limits: Record<string, string>;
  unit_ceilings: Record<string, string>;
  verified: string[];
  authorized: string[];
  model_limits?: Row;
};

function resource(value: unknown): value is Resource {
  if (!isRow(value)) return false;
  return (
    ["ref", "consent_version", "version", "kind"].every(
      (key) => typeof value[key] === "string",
    ) &&
    ["online", "disabled", "admission_enabled"].every(
      (key) => typeof value[key] === "boolean",
    ) &&
    ["runtime_ceiling", "runtime_limit"].every(
      (key) => value[key] === null || typeof value[key] === "number",
    ) &&
    [value.unit_limits, value.unit_ceilings].every(
      (units) =>
        isRow(units) &&
        Object.values(units).every((limit) => typeof limit === "string"),
    ) &&
    [value.verified, value.authorized].every(
      (caps) =>
        Array.isArray(caps) && caps.every((cap) => typeof cap === "string"),
    )
  );
}

export function ExecutorResources({
  request,
  canManage,
}: {
  request: RequestView;
  canManage: boolean;
}) {
  const { t } = useEssence();
  const [position, setPosition] = useState({ cursor: "", revision: 0 });
  const [page, setPage] = useState<{
    position: typeof position;
    rows: Resource[];
    next: string;
    error?: WorkspaceError;
  }>();
  const [edit, setEdit] = useState<Resource | null>(null);
  const [receipt, setReceipt] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void request("executors", { cursor: position.cursor }, controller.signal)
      .then((reply) => {
        if (!Array.isArray(reply.items) || !reply.items.every(resource))
          throw new WorkspaceError("INVALID_RESPONSE");
        if (!controller.signal.aborted)
          setPage({
            position,
            rows: reply.items,
            next:
              typeof reply.next_cursor === "string" ? reply.next_cursor : "",
          });
      })
      .catch((e) => {
        if (!controller.signal.aborted)
          setPage({ position, rows: [], next: "", error: failure(e) });
      });
    return () => controller.abort();
  }, [position, request]);

  function load(cursor: string) {
    setEdit(null);
    setPosition((old) => ({ cursor, revision: old.revision + 1 }));
  }

  return (
    <>
      <div className="switcher">
        <button
          disabled={edit !== null}
          onClick={() => {
            setReceipt("");
            load("");
          }}
        >
          {t("Refresh resources", "刷新资源")}
        </button>
        {page?.position === position && page.next && (
          <button disabled={edit !== null} onClick={() => load(page.next)}>
            {t("Next page", "下一页")}
          </button>
        )}
      </div>
      {receipt && (
        <p role="status">
          {t("Saved configuration", "已保存配置")} {receipt}
        </p>
      )}
      {page?.position !== position ? (
        <p role="status">{t("Loading resources…", "正在读取资源…")}</p>
      ) : page.error ? (
        <p role="alert">{message(page.error, t)}</p>
      ) : !page.rows.length ? (
        <p>
          {t("No active executor registrations.", "没有有效的执行器登记。")}
        </p>
      ) : (
        <div className="table-scroll">
          <table>
            <caption>{t("Registered executors", "已登记执行器")}</caption>
            <thead>
              <tr>
                <th scope="col">{t("Executor", "执行器")}</th>
                <th scope="col">{t("Capabilities", "能力")}</th>
                <th scope="col">
                  {t("Current admission limits", "当前准入限额")}
                </th>
                <th scope="col">{t("Admission", "准入")}</th>
                {canManage && <th scope="col">{t("Settings", "设置")}</th>}
              </tr>
            </thead>
            <tbody>
              {page.rows.map((row) => (
                <tr key={row.ref}>
                  <th scope="row">
                    {row.kind === "project_model_offline"
                      ? t("Offline model", "离线模型")
                      : row.kind}
                    <br />
                    <code>{row.ref}</code>
                  </th>
                  <td>
                    {t("Verified", "已验证")} · {row.verified.join(", ") || "—"}
                    <br />
                    {t("Authorized", "已授权")} ·{" "}
                    {row.authorized.join(", ") || "—"}
                  </td>
                  <td>
                    {t("Runtime (s)", "运行时限（秒）")} ·{" "}
                    {row.runtime_limit ?? "—"}
                    {Object.entries(row.unit_limits).map(([unit, limit]) => (
                      <div key={unit}>
                        {unit} · {limit}
                      </div>
                    ))}
                    {isRow(row.model_limits) && (
                      <div>
                        {t("Model input", "模型输入")} ·{" "}
                        {String(row.model_limits.input_items)}
                        {t(" items / ", " 项 / ")}
                        {String(row.model_limits.input_utf8_bytes)} B
                        <br />
                        {t("Model response", "模型响应")} ·{" "}
                        {String(row.model_limits.response_bytes)} B
                      </div>
                    )}
                  </td>
                  <td>
                    {row.admission_enabled
                      ? t("Enabled", "已启用")
                      : row.disabled
                        ? t("Disabled", "已停用")
                        : t("Offline", "离线")}
                    <br />
                    {t("Configuration", "配置版本")} {row.version}
                  </td>
                  {canManage && (
                    <td>
                      <button
                        disabled={edit !== null}
                        onClick={() => {
                          setReceipt("");
                          setEdit(row);
                        }}
                      >
                        {t("Edit admission", "编辑准入")}
                      </button>
                    </td>
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {canManage && edit && (
        <ResourceEditor
          key={edit.ref}
          request={request}
          row={edit}
          cancel={() => setEdit(null)}
          saved={(version) => {
            setReceipt(version);
            load("");
          }}
        />
      )}
    </>
  );
}

function ResourceEditor({
  row,
  request,
  cancel,
  saved,
}: {
  row: Resource;
  request: RequestView;
  cancel: () => void;
  saved: (version: string) => void;
}) {
  const { t } = useEssence();
  const [pending, setPending] = useState(false);
  const [retry, setRetry] = useState<Row | null>(null);
  const [error, setError] = useState<WorkspaceError | null>(null);
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const data = new FormData(event.currentTarget);
    const input = retry ?? {
      key: crypto.randomUUID(),
      ref: row.ref,
      version: row.version,
      consent_version: row.consent_version,
      disabled: !row.online || data.has("disabled"),
      max_seconds:
        row.runtime_ceiling === null ? null : Number(data.get("runtime")),
      unit_limits: Object.fromEntries(
        Object.entries(row.unit_limits)
          .map(([unit, limit]) => ({
            unit,
            limit,
            edited: data.get("unit:" + unit),
          }))
          .filter(({ limit, edited }) => edited !== limit)
          .map(({ unit, edited }) => [unit, edited]),
      ),
    };
    setPending(true);
    setError(null);
    try {
      const reply = await request("configure_executor", input);
      if (typeof reply.version !== "string")
        throw new WorkspaceError("INVALID_RESPONSE");
      saved(reply.version);
    } catch (e) {
      const err = failure(e);
      setError(err);
      setRetry(
        ["UNAVAILABLE", "NETWORK", "INVALID_RESPONSE"].includes(err.code)
          ? input
          : null,
      );
    } finally {
      setPending(false);
    }
  }

  return (
    <form className="governance-form" onSubmit={submit}>
      <h2>{t("Executor admission settings", "执行器准入设置")}</h2>
      <p>
        <code>{row.ref}</code>
      </p>
      <p>
        {t(
          "Changes apply to new claims. Active runs retain their original limits.",
          "改动适用于新认领。运行中的任务沿用原限额。",
        )}
      </p>
      <fieldset disabled={pending || retry !== null}>
        <label>
          <input
            type="checkbox"
            name="disabled"
            defaultChecked={row.disabled || !row.online}
            disabled={!row.online}
          />
          {t("Disable new claims", "停用新认领")}
        </label>
        {row.runtime_ceiling !== null && (
          <label>
            {t("Runtime limit (seconds)", "运行时限（秒）")} ·{" "}
            {t("Ceiling", "上限")} {row.runtime_ceiling}
            <input
              type="number"
              name="runtime"
              min="1"
              step="1"
              max={row.runtime_ceiling}
              defaultValue={row.runtime_limit ?? undefined}
              required
            />
          </label>
        )}
        {Object.entries(row.unit_limits).map(([unit, limit]) => (
          <label key={unit}>
            {unit} · {t("Ceiling", "上限")} {row.unit_ceilings[unit]}
            <input
              name={"unit:" + unit}
              inputMode="numeric"
              pattern="0|[1-9][0-9]{0,18}"
              defaultValue={limit}
              required
            />
          </label>
        ))}
      </fieldset>
      {error && (
        <p role="alert">
          {error.code === "SCHEMA_INVALID"
            ? t(
                "Use the registered units and their approved limits.",
                "请使用已登记的单位，并遵守获准上限。",
              )
            : message(error, t)}
        </p>
      )}
      <div className="switcher">
        <button type="submit" disabled={pending}>
          {retry
            ? t("Retry original save", "重试原保存")
            : t("Save settings", "保存设置")}
        </button>
        <button type="button" onClick={cancel} disabled={pending}>
          {t("Close settings", "关闭设置")}
        </button>
      </div>
    </form>
  );
}
