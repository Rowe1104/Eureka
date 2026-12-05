import { type Dispatch, type SetStateAction, type FormEvent } from "react";
import { useEssence } from "./essence";
import { Fields } from "./presentation";
import type { Row } from "./data";
import { failure, message, WorkspaceError, type RequestView } from "./messages";
type Mode = "preview" | "review" | "publish";
type Input = {
  ref: string;
  projection: string;
  decision: string;
  review: string;
  reason: string;
  key: string;
  confirmed: boolean;
};
type Step = {
  input: Input;
  result: Row | null;
  error: WorkspaceError | null;
  uncertain: boolean;
  pending: boolean;
};
type Draft = { mode: Mode; preview: Step; review: Step; publish: Step };
function step(): Step {
  return {
    input: {
      ref: "",
      projection: "",
      decision: "",
      review: "",
      reason: "",
      key: crypto.randomUUID(),
      confirmed: false,
    },
    result: null,
    error: null,
    uncertain: false,
    pending: false,
  };
}
export function initialDraft(): Draft {
  return { mode: "preview", preview: step(), review: step(), publish: step() };
}
export default function Governance({
  request,
  draft,
  setDraft,
  review,
  publish,
}: {
  request: RequestView;
  draft: Draft;
  setDraft: Dispatch<SetStateAction<Draft>>;
  review: boolean;
  publish: boolean;
}) {
  const { t } = useEssence(),
    mode = draft.mode === "preview" && !review ? "publish" : draft.mode,
    selected = draft[mode],
    input = selected.input,
    busy = selected.pending;
  function update(values: Partial<Input>) {
    setDraft((old) => ({
      ...old,
      [mode]: {
        ...old[mode],
        error: null,
        result: null,
        input: {
          ...old[mode].input,
          ...values,
          confirmed: values.confirmed ?? false,
        },
      },
    }));
  }
  function choose(next: Mode) {
    setDraft((old) => ({ ...old, mode: next }));
  }
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const args: Row = { ref: input.ref };
    if (mode !== "preview") {
      if (!input.confirmed) return;
      Object.assign(args, {
        projection: input.projection,
        reason: input.reason,
        key: input.key,
      });
      if (mode === "review") args.decision = input.decision;
      else args.review = input.review;
    }
    setDraft((old) => ({
      ...old,
      [mode]: { ...old[mode], result: null, error: null, pending: true },
    }));
    try {
      const r = await request(mode, args);
      const receipt = {
        preview: "public_projection_ref",
        review: "review_ref",
        publish: "publication_ref",
      }[mode];
      if (typeof r[receipt] !== "string" || !r[receipt])
        throw new WorkspaceError("INVALID_RESPONSE");
      setDraft((old) => ({
        ...old,
        [mode]: {
          ...old[mode],
          result: r,
          error: null,
          uncertain: false,
          pending: false,
        },
      }));
    } catch (e) {
      const err = failure(e);
      setDraft((old) => ({
        ...old,
        [mode]: {
          ...old[mode],
          result: null,
          error: err,
          pending: false,
          uncertain:
            mode !== "preview" &&
            ["UNAVAILABLE", "NETWORK", "INVALID_RESPONSE"].includes(err.code),
        },
      }));
    }
  }
  function usePreview() {
    const r = selected.result;
    if (typeof r?.public_projection_ref !== "string" || draft.review.uncertain)
      return;
    const digest = r.public_projection_ref;
    const next = step();
    setDraft((old) => ({
      ...old,
      mode: "review",
      review: {
        ...next,
        input: { ...next.input, ref: input.ref, projection: digest },
      },
    }));
  }
  const steps: Mode[] = [
    ...(review ? (["preview", "review"] as const) : []),
    ...(publish ? (["publish"] as const) : []),
  ];
  const names = {
    preview: t("Check public projection", "核对公开投影"),
    review: t("Independent review", "独立审查"),
    publish: t("Approve publication", "批准发布"),
  };
  return (
    <>
      <div className="switcher" aria-label={t("Publication steps", "发布步骤")}>
        {steps.map((m) => (
          <button
            key={m}
            data-mode={m}
            disabled={busy}
            aria-pressed={mode === m}
            onClick={() => choose(m)}
          >
            {names[m]}
          </button>
        ))}
      </div>
      <div className="split">
        <form className="sheet" onSubmit={submit}>
          <fieldset disabled={busy || selected.uncertain}>
            <label>
              {t("Judgment version reference", "判断版本引用")}
              <input
                name="judgment"
                required
                value={input.ref}
                onChange={(e) =>
                  update({ ref: e.target.value, projection: "" })
                }
              />
            </label>
            {mode !== "preview" && (
              <>
                <label>
                  {t("Public projection digest", "公开投影摘要")}
                  <input
                    name="projection"
                    required
                    pattern="[a-f0-9]{64}"
                    value={input.projection}
                    onChange={(e) => update({ projection: e.target.value })}
                  />
                </label>
                {mode === "review" ? (
                  <label>
                    {t("Review decision", "审查决定")}
                    <select
                      required
                      name="decision"
                      value={input.decision}
                      onChange={(e) => update({ decision: e.target.value })}
                    >
                      <option disabled value="">
                        {t("Choose a decision", "选择决定")}
                      </option>
                      <option value="approve">{t("Approve", "通过")}</option>
                      <option value="reject">{t("Reject", "拒绝")}</option>
                    </select>
                  </label>
                ) : (
                  <label>
                    {t("Independent review reference", "独立审查引用")}
                    <input
                      required
                      name="review"
                      value={input.review}
                      onChange={(e) => update({ review: e.target.value })}
                    />
                  </label>
                )}
                <label>
                  {t("Reason", "理由")}
                  <textarea
                    required
                    maxLength={4096}
                    name="reason"
                    value={input.reason}
                    onChange={(e) => update({ reason: e.target.value })}
                  />
                </label>
                <label>
                  {t(
                    "Command ID · reuse for retry",
                    "命令 ID（原请求重试沿用）",
                  )}
                  <input
                    required
                    name="key"
                    value={input.key}
                    onChange={(e) => update({ key: e.target.value })}
                  />
                </label>
                <label className="confirm">
                  <input
                    type="checkbox"
                    required
                    checked={input.confirmed}
                    onChange={(e) => update({ confirmed: e.target.checked })}
                  />
                  {t(
                    "I checked the judgment version, projection and decision.",
                    "我已核对判断版本、公开投影和本次决定。",
                  )}
                </label>
              </>
            )}
          </fieldset>
          <button className="primary" disabled={busy}>
            {busy
              ? t("Submitting…", "正在提交…")
              : selected.uncertain
                ? t("Retry original command", "重试原命令")
                : mode === "preview"
                  ? t("View public projection", "查看公开投影")
                  : mode === "review"
                    ? t("Sign review decision", "签署审查决定")
                    : t("Confirm publication", "确认批准发布")}
          </button>
        </form>
        <aside className="detail" aria-live="polite">
          <h2>
            {mode === "preview"
              ? t("Public projection", "待审公开投影")
              : t("Governance receipt", "治理回执")}
          </h2>
          {selected.error && <p role="alert">{message(selected.error, t)}</p>}
          {selected.uncertain && (
            <p>
              {t(
                "Outcome unknown. Retry with the original inputs and command ID.",
                "结果未明。请用原输入与原命令 ID 重试。",
              )}
            </p>
          )}
          {selected.result ? (
            <>
              <Fields row={selected.result} />
              {mode === "preview" && !draft.review.uncertain && (
                <button className="link" onClick={usePreview}>
                  {t("Review this projection", "审查此投影")} →
                </button>
              )}
            </>
          ) : (
            !selected.error && (
              <p>
                {mode === "preview"
                  ? t(
                      "Enter a judgment version to retrieve its approved projection fields.",
                      "输入判断版本，查看服务允许展示的投影字段。",
                    )
                  : t(
                      "The host returns a receipt after processing this command.",
                      "宿主处理命令后在这里显示回执。",
                    )}
              </p>
            )
          )}
        </aside>
      </div>
    </>
  );
}
