import { useState, type FormEvent } from "react";
import { query, type Row } from "./data";
import { Fields } from "./views";

export default function Governance({ access }: { access: string }) {
  const [mode, setMode] = useState<"preview" | "review" | "publish">("preview");
  const [judgment, setJudgment] = useState("");
  const [projection, setProjection] = useState("");
  const [key, setKey] = useState(() => crypto.randomUUID());
  const [result, setResult] = useState<Row | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    setResult(null);
    try {
      const args: Row = { ref: judgment };
      if (mode !== "preview") {
        Object.assign(args, { projection, key, reason: form.get("reason") });
        if (mode === "review") args.decision = form.get("decision");
        else args.review = form.get("review");
      }
      const r = await query(access, mode, args);
      if (mode === "preview") {
        if (typeof r.public_projection_ref !== "string")
          throw Error("公开投影缺少摘要。");
        setProjection(r.public_projection_ref);
      }
      setResult(r);
    } catch (e) {
      setError(e instanceof Error ? e.message : "操作失败。");
    } finally {
      setBusy(false);
    }
  }
  function select(next: typeof mode) {
    setMode(next);
    setResult(null);
    setError("");
    setKey(crypto.randomUUID());
  }
  return (
    <>
      <div className="switcher">
        {(["preview", "review", "publish"] as const).map((m, i) => (
          <button
            key={m}
            disabled={busy}
            aria-pressed={m === mode}
            onClick={() => select(m)}
          >
            {["核对公开投影", "独立审查", "批准发布"][i]}
          </button>
        ))}
      </div>
      <form onSubmit={submit} className="sheet" key={mode}>
        <fieldset disabled={busy}>
          <label>
            判断版本引用
            <input
              required
              value={judgment}
              onChange={(e) => {
                setJudgment(e.target.value);
                setProjection("");
                setResult(null);
              }}
            />
          </label>
          {mode !== "preview" && (
            <>
              <label>
                公开投影摘要
                <input
                  required
                  pattern="[a-f0-9]{64}"
                  value={projection}
                  onChange={(e) => setProjection(e.target.value)}
                />
              </label>
              {mode === "publish" ? (
                <label>
                  独立审查引用
                  <input required name="review" />
                </label>
              ) : (
                <label>
                  审查决定
                  <select required name="decision" defaultValue="">
                    <option value="" disabled>
                      选择决定
                    </option>
                    <option value="approve">通过</option>
                    <option value="reject">拒绝</option>
                  </select>
                </label>
              )}
              <label>
                理由
                <textarea required maxLength={4096} name="reason" />
              </label>
              <label>
                命令 ID（原请求重试沿用）
                <input
                  required
                  value={key}
                  onChange={(e) => setKey(e.target.value as typeof key)}
                />
              </label>
              <label className="confirm">
                <input type="checkbox" required />
                我已核对判断版本、公开投影和本次决定。
              </label>
            </>
          )}
          <button className="primary">
            {busy
              ? "正在提交…"
              : mode === "preview"
                ? "查看公开投影"
                : mode === "review"
                  ? "签署审查决定"
                  : "确认批准发布"}
          </button>
        </fieldset>
      </form>
      {error && <p role="alert">{error}</p>}
      {result && (
        <section aria-live="polite">
          <h3>{mode === "preview" ? "待审公开投影" : "治理回执"}</h3>
          <Fields row={result} />
        </section>
      )}
    </>
  );
}
