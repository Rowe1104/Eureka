"use client";
import Link from "next/link";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { query, screens, type Row, type Screen } from "./data";
import { useEssence } from "./essence";
import Governance, { initialDraft } from "./governance";
import { failure, message, WorkspaceError } from "./messages";
import { ResearchPage, type Position } from "./research-page";

const titles: Record<Screen, string> = {
  timeline: "Research timeline",
  evidence: "Claims & evidence",
  coverage: "Observation coverage",
  tasks: "My tasks",
  operations: "Operations overview",
  diagnostics: "Tasks & permits",
  budget: "Budget accounts",
  governance: "Publication governance",
};
const groups = [
  { name: ["Research", "科研"], views: ["timeline", "evidence", "coverage"] },
  { name: ["Tasks", "任务"], views: ["tasks"] },
  {
    name: ["Operations", "运行"],
    views: ["operations", "diagnostics", "budget"],
  },
  { name: ["Governance", "治理"], views: ["governance"] },
] as const;
const first: Position = { cursor: "", record: null };
type Session = {
  access: string;
  name: string;
  project: string;
  landing: Screen;
  review: boolean;
  publish: boolean;
};

function Studio({
  session,
  leave,
}: {
  session: Session;
  leave: (e?: WorkspaceError) => void;
}) {
  const { t } = useEssence(),
    [screen, setScreen] = useState(session.landing),
    [positions, setPositions] = useState<Partial<Record<Screen, Position>>>({}),
    [draft, setDraft] = useState(initialDraft);
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    history.replaceState(history.state, "", "#" + session.landing);
    function back() {
      const key = location.hash.slice(1);
      if (Object.hasOwn(screens, key)) setScreen(key as Screen);
      else setScreen(session.landing);
    }
    window.addEventListener("popstate", back);
    return () => {
      active.current = false;
      window.removeEventListener("popstate", back);
    };
  }, [session.landing]);
  const request = useCallback(
    async (view: string, input: Row = {}, signal?: AbortSignal) => {
      try {
        return await query(session.access, view, input, signal);
      } catch (e) {
        const err = failure(e);
        if (active.current && !signal?.aborted) {
          if (err.code === "REVOKED") leave(err);
          else if (err.code === "INVALID_CREDENTIAL") {
            try {
              await query(session.access, "entry", {}, signal);
            } catch (check) {
              const denied = failure(check);
              if (
                active.current &&
                !signal?.aborted &&
                ["INVALID_CREDENTIAL", "REVOKED", "SCOPE_DENIED"].includes(
                  denied.code,
                )
              )
                leave(denied);
            }
          }
        }
        throw err;
      }
    },
    [session.access, leave],
  );
  function navigate(key: Screen) {
    if (screen !== key) {
      history.pushState(history.state, "", "#" + key);
      setScreen(key);
    }
  }
  const current =
    groups.find((g) => g.views.some((v) => v === screen)) ?? groups[0];
  return (
    <section className="studio">
      <div className="byline">
        <span>
          Studio / {t("Project", "项目")} <code>{session.project}</code>
        </span>
        <span>
          {session.name}{" "}
          <button className="outline" onClick={() => leave()}>
            {t("Sign out", "退出")}
          </button>
        </span>
      </div>
      <nav className="groups" aria-label={t("Studio sections", "科研空间分区")}>
        {groups.map((g) => (
          <button
            key={g.views[0]}
            data-group={g.views[0]}
            aria-current={current === g ? "page" : undefined}
            onClick={() => navigate(g.views[0])}
          >
            {t(g.name[0], g.name[1])}
          </button>
        ))}
      </nav>
      {current.views.length > 1 && (
        <nav
          className="local-nav"
          aria-label={t("Section views", "当前分区视图")}
        >
          {current.views.map((v) => (
            <button
              key={v}
              data-view={v}
              aria-current={screen === v ? "page" : undefined}
              onClick={() => navigate(v)}
            >
              {t(titles[v], screens[v])}
            </button>
          ))}
        </nav>
      )}
      <h1>{t(titles[screen], screens[screen])}</h1>
      {screen === "governance" ? (
        session.review || session.publish ? (
          <Governance
            request={request}
            draft={draft}
            setDraft={setDraft}
            review={session.review}
            publish={session.publish}
          />
        ) : (
          <p role="alert">{message(new WorkspaceError("SCOPE_DENIED"), t)}</p>
        )
      ) : (
        <ResearchPage
          key={screen}
          screen={screen}
          request={request}
          position={positions[screen] ?? first}
          move={(p) => setPositions((old) => ({ ...old, [screen]: p }))}
        />
      )}
    </section>
  );
}
export default function Workbench() {
  const { t } = useEssence(),
    [session, setSession] = useState<Session | null>(null),
    [error, setError] = useState<WorkspaceError | null>(null),
    [busy, setBusy] = useState(false);
  const epoch = useRef(0),
    form = useRef<HTMLFormElement>(null);
  const leave = useCallback((reason?: WorkspaceError) => {
    epoch.current++;
    setSession(null);
    setBusy(false);
    setError(reason ?? null);
    form.current?.reset();
    history.replaceState(history.state, "", location.pathname);
  }, []);
  useEffect(() => {
    const clear = () => leave();
    const visibility = () => {
      if (document.hidden) clear();
    };
    window.addEventListener("pagehide", clear);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      epoch.current++;
      window.removeEventListener("pagehide", clear);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [leave]);
  async function enter(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const ticket = ++epoch.current,
      access = String(new FormData(e.currentTarget).get("access") ?? "");
    setError(null);
    setBusy(true);
    try {
      const r = await query(access, "entry");
      if (ticket !== epoch.current) return;
      if (
        typeof r.identity !== "string" ||
        typeof r.project_id !== "string" ||
        typeof r.landing !== "string" ||
        !Object.hasOwn(screens, r.landing)
      )
        throw new WorkspaceError("INVALID_RESPONSE");
      form.current?.reset();
      setSession({
        access,
        name: r.identity,
        project: r.project_id,
        landing: r.landing as Screen,
        review: r.can_review === true,
        publish: r.can_publish === true,
      });
    } catch (err) {
      if (ticket === epoch.current) setError(failure(err));
    } finally {
      if (ticket === epoch.current) setBusy(false);
    }
  }
  if (session) return <Studio session={session} leave={leave} />;
  return (
    <article className="wrap">
      <section className="entry">
        <p className="eyebrow">{t("Private Studio", "私有科研空间")}</p>
        <h1>{t("Enter your research project", "进入研究项目")}</h1>
        <p className="lede">
          {t(
            "Use the personal access code issued by your project host through a private channel.",
            "使用项目负责人通过私密通道发放的个人访问码。",
          )}
        </p>
        <form ref={form} onSubmit={enter}>
          <label>
            {t("Personal access code", "个人访问码")}
            <input
              type="password"
              name="access"
              maxLength={2048}
              autoComplete="off"
              required
            />
          </label>
          <button className="primary" disabled={busy}>
            {busy
              ? t("Connecting…", "正在连接…")
              : t("Enter Studio", "进入工作台")}
          </button>
        </form>
        {error && <p role="alert">{message(error, t)}</p>}
        <p>
          <Link href="/" className="text-link">
            {t("Return to the observatory", "返回观测站")}
          </Link>
        </p>
      </section>
    </article>
  );
}
