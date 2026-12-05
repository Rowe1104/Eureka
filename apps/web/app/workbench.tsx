"use client";
import { useEffect, useState, type FormEvent } from "react";
import {
  display,
  query,
  rowsFor,
  screens,
  type Screen,
  type Row,
} from "./data";
import { Equivalent, Fields, View } from "./views";
import Governance from "./governance";

function ResearchPage({ access, screen }: { access: string; screen: Screen }) {
  const [cursor, setCursor] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [record, setRecord] = useState<{
    view: "task" | "record";
    ref: string;
  } | null>(null);
  const [reference, setReference] = useState("");
  const [result, setResult] = useState<{ data: Row; rows: Row[] } | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let current = true;
    query(
      access,
      record?.view ?? screen,
      record ? { ref: record.ref } : { cursor },
    )
      .then((data) => {
        const rows = record ? [data] : rowsFor(screen, data);
        if (current) setResult({ data, rows });
      })
      .catch((e) => {
        if (current) setError(e instanceof Error ? e.message : "查询失败。");
      });
    return () => {
      current = false;
    };
  }, [access, screen, cursor, refresh, record]);
  function clear() {
    setError("");
    setResult(null);
  }
  function open(view: "record" | "task", ref: string) {
    clear();
    setRecord({ view, ref });
  }
  const data = result?.data;
  return (
    <>
      <div className="tools">
        <button
          onClick={() => {
            clear();
            setCursor("");
            setRecord(null);
            setRefresh(refresh + 1);
          }}
        >
          {record ? "返回列表" : "刷新到最新"}
        </button>
        {screen === "evidence" && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              open("record", reference);
            }}
          >
            <label>
              记录 / 回执引用
              <input
                required
                value={reference}
                onChange={(e) => setReference(e.target.value)}
              />
            </label>
            <button>查询记录</button>
          </form>
        )}
      </div>
      {error ? (
        <p role="alert">{error}</p>
      ) : !result ? (
        <p role="status">正在读取授权数据…</p>
      ) : (
        <>
          {data &&
            (typeof data.as_of === "string" ||
              typeof data.snapshot_ref === "string") && (
              <div className="meta">
                {typeof data.as_of === "string" && (
                  <span>
                    数据时间 <time>{data.as_of}</time>
                  </span>
                )}
                {typeof data.total === "number" && (
                  <span>授权记录 {data.total}</span>
                )}
                {typeof data.snapshot_ref === "string" && (
                  <span>
                    快照 <code>{data.snapshot_ref}</code>
                  </span>
                )}
              </div>
            )}
          {record ? (
            <>
              <h3>{record.view === "task" ? "任务详情" : "授权记录"}</h3>
              <Fields row={result.data} />
            </>
          ) : (
            <>
              <View screen={screen} rows={result.rows} open={open} />
              <Equivalent rows={result.rows} />
              {typeof data?.next_cursor === "string" && (
                <button
                  onClick={() => {
                    clear();
                    setCursor(String(data.next_cursor));
                  }}
                >
                  下一页
                </button>
              )}
            </>
          )}
        </>
      )}
    </>
  );
}
export default function Workbench() {
  const [session, setSession] = useState<{
    access: string;
    name: string;
    project: string;
  } | null>(null);
  const [screen, setScreen] = useState<Screen>("timeline");
  const [error, setError] = useState(""),
    [busy, setBusy] = useState(false);
  useEffect(() => {
    const leave = () => setSession(null);
    window.addEventListener("pagehide", leave);
    return () => window.removeEventListener("pagehide", leave);
  }, []);
  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const access = String(new FormData(form).get("access") ?? "");
    setBusy(true);
    setError("");
    try {
      const r = await query(access, "entry");
      if (typeof r.identity !== "string" || typeof r.project_id !== "string")
        throw Error("身份回执无效。");
      form.reset();
      if (typeof r.landing !== "string" || !Object.hasOwn(screens, r.landing))
        throw Error("工作台入口无效。");
      setScreen(r.landing as Screen);
      setSession({ access, name: r.identity, project: r.project_id });
    } catch (e) {
      setError(e instanceof Error ? e.message : "连接失败。");
    } finally {
      setBusy(false);
    }
  }
  return (
    <main>
      <header className="mast">
        <h1>Eureka</h1>
        <span>科研工作台</span>
        {session && (
          <div className="identity">
            {session.name}
            <button
              onClick={() => {
                setSession(null);
                setError("");
              }}
            >
              退出
            </button>
          </div>
        )}
      </header>
      {!session ? (
        <section className="entry">
          <div className="rule" />
          <h2>进入研究项目</h2>
          <p>使用项目负责人通过私密通道发放的个人访问码。</p>
          <form onSubmit={login}>
            <label>
              个人访问码
              <input
                type="password"
                required
                maxLength={2048}
                name="access"
                autoComplete="off"
              />
            </label>
            <button className="primary" disabled={busy}>
              {busy ? "正在连接…" : "进入工作台"}
            </button>
          </form>
          {error && <p role="alert">{error}</p>}
        </section>
      ) : (
        <div className="workspace">
          <nav aria-label="工作台视图">
            {(Object.keys(screens) as Screen[]).map((s) => (
              <button
                aria-current={screen === s ? "page" : undefined}
                onClick={() => setScreen(s)}
                key={s}
              >
                {screens[s]}
              </button>
            ))}
          </nav>
          <section className="panel">
            <p className="eyebrow">
              项目 <code>{display(session.project)}</code>
            </p>
            <h2>{screens[screen]}</h2>
            {screen === "governance" ? (
              <Governance access={session.access} />
            ) : (
              <ResearchPage
                key={screen}
                access={session.access}
                screen={screen}
              />
            )}
          </section>
        </div>
      )}
    </main>
  );
}
