"use client";
import Link from "next/link";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
} from "react";
import { isRow, query, screens, type Row, type Screen } from "./data";
import { useEssence } from "./essence";
import { ResearchEvents } from "./events";
import { readFoundation } from "./foundation-reads";
import Governance, { initialDraft } from "./governance";
import { failure, message, WorkspaceError } from "./messages";
import { ResearchPage, type Position } from "./research-page";
import { ResearchFoundation } from "./research-foundation";
import { ExecutorResources } from "./executor-resources";

const titles: Record<Screen, string> = {
  goals: "Research goals",
  research_foundation: "Research foundation",
  timeline: "Research timeline",
  events: "Research events",
  decisions: "Research decisions",
  decision_rounds: "Decision rounds",
  evidence: "Claims & evidence",
  knowledge: "Research knowledge",
  coverage: "Observation coverage",
  tasks: "My tasks",
  operations: "Operations overview",
  diagnostics: "Tasks & permits",
  budget: "Budget accounts",
  executors: "Executor resources",
  governance: "Publication governance",
  methods: "Protocols, methods & strategies",
};
const groups = [
  {
    name: ["Research", "科研"],
    views: [
      "timeline",
      "events",
      "goals",
      "research_foundation",
      "decisions",
      "decision_rounds",
      "evidence",
      "coverage",
      "knowledge",
    ],
  },
  { name: ["Tasks", "任务"], views: ["tasks"] },
  {
    name: ["Operations", "运行"],
    views: ["operations", "diagnostics", "budget", "executors"],
  },
  { name: ["Governance", "治理"], views: ["governance", "methods"] },
] as const;
const first: Position = { cursor: "", record: null };
type Session = {
  access: string;
  name: string;
  project: string;
  landing: Screen;
  review: boolean;
  publish: boolean;
  manageExecutors: boolean;
  views: Set<Screen>;
  signal: AbortSignal;
  participation: string | null;
  preview: Row | null;
  eventAuthorization: string | null;
};

function sessionViews(entry: Row): Set<Screen> {
  const views = new Set<Screen>();
  if (entry.can_read_research === true)
    for (const view of ["timeline", "evidence", "coverage"] as const)
      views.add(view);
  if (entry.can_read_goals === true) views.add("goals");
  if (typeof entry.event_authorization === "string") views.add("events");
  if (entry.can_read_knowledge === true) views.add("knowledge");
  if (entry.can_read_methods === true) views.add("methods");
  if (entry.can_read_tasks === true) views.add("tasks");
  if (entry.can_read_operations === true) {
    for (const view of [
      "operations",
      "diagnostics",
      "budget",
      "executors",
    ] as const)
      views.add(view);
    if (entry.can_read_goals === true) {
      views.add("decisions");
      views.add("decision_rounds");
    }
  }
  if (entry.can_review === true || entry.can_publish === true)
    views.add("governance");
  return views;
}

function Studio({
  session,
  leave,
}: {
  session: Session;
  leave: (e?: WorkspaceError) => void;
}) {
  const { t } = useEssence(),
    [screen, setScreen] = useState(session.landing),
    [foundationAvailable, setFoundationAvailable] = useState(false),
    [preview, setPreview] = useState(session.preview),
    [positions, setPositions] = useState<Partial<Record<Screen, Position>>>({}),
    [draft, setDraft] = useState(initialDraft);
  const move = useCallback(
    (position: Position) =>
      setPositions((old) => ({ ...old, [screen]: position })),
    [screen],
  );
  useEffect(() => {
    history.replaceState(history.state, "", "#" + session.landing);
  }, [session]);
  useEffect(() => {
    function back() {
      const key = location.hash.slice(1) as Screen;
      if (
        session.views.has(key) ||
        (key === "research_foundation" && foundationAvailable)
      )
        setScreen(key);
      else setScreen(session.landing);
    }
    window.addEventListener("popstate", back);
    return () => {
      window.removeEventListener("popstate", back);
    };
  }, [session, foundationAvailable]);
  const verify = useCallback(
    async (signal: AbortSignal) => {
      try {
        const entry = await query(session.access, "entry", {}, signal);
        const views = sessionViews(entry);
        if (
          !signal.aborted &&
          (entry.project_id !== session.project ||
            entry.identity !== session.name ||
            (entry.event_authorization ?? null) !==
              session.eventAuthorization ||
            (entry.can_review === true) !== session.review ||
            (entry.can_publish === true) !== session.publish ||
            (entry.can_manage_executors === true) !== session.manageExecutors ||
            views.size !== session.views.size ||
            [...views].some((view) => !session.views.has(view)))
        ) {
          leave(new WorkspaceError("REVOKED"));
        } else if (!signal.aborted) {
          setPreview(isRow(entry.preview) ? entry.preview : null);
        }
      } catch (e) {
        const err = failure(e);
        if (
          !signal.aborted &&
          [
            "INVALID_CREDENTIAL",
            "REVOKED",
            "SCOPE_DENIED",
            "PROJECT_PAUSED",
          ].includes(err.code)
        )
          leave(err);
      }
    },
    [session, leave],
  );
  useEffect(() => {
    const controller = new AbortController();
    const signal = AbortSignal.any([controller.signal, session.signal]);
    let timer: ReturnType<typeof setTimeout>;
    async function recheck() {
      await verify(signal);
      if (!signal.aborted) timer = setTimeout(recheck, 15_000);
    }
    timer = setTimeout(recheck, 15_000);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [session.signal, verify]);
  const request = useCallback(
    async (view: string, input: Row = {}, signal?: AbortSignal) => {
      const scoped = signal
        ? AbortSignal.any([signal, session.signal])
        : session.signal;
      try {
        const result = await query(session.access, view, input, scoped);
        scoped.throwIfAborted();
        return result;
      } catch (e) {
        const err = failure(e);
        if (!scoped.aborted) {
          if (["REVOKED", "PROJECT_PAUSED"].includes(err.code)) leave(err);
          else if (["INVALID_CREDENTIAL", "SCOPE_DENIED"].includes(err.code))
            await verify(scoped);
        }
        throw err;
      }
    },
    [session, leave, verify],
  );
  useEffect(() => {
    if (!session.views.has("goals")) return;
    const controller = new AbortController();
    let retry: ReturnType<typeof setTimeout>;
    async function checkFoundation() {
      try {
        await readFoundation(
          request,
          session.project,
          undefined,
          1,
          null,
          controller.signal,
        );
        if (!controller.signal.aborted) setFoundationAvailable(true);
      } catch (err) {
        if (
          !controller.signal.aborted &&
          !["BAD_REQUEST", "SCOPE_DENIED"].includes(failure(err).code)
        )
          retry = setTimeout(checkFoundation, 15_000);
      }
    }
    void checkFoundation();
    return () => {
      controller.abort();
      clearTimeout(retry);
    };
  }, [request, session]);
  function navigate(key: Screen) {
    if (screen !== key) {
      history.pushState(history.state, "", "#" + key);
      setScreen(key);
    }
  }
  const available = groups
    .map(({ name, views }) => ({
      name,
      views: views.filter((view) =>
        view === "research_foundation"
          ? foundationAvailable
          : session.views.has(view),
      ),
    }))
    .filter(({ views }) => views.length);
  const current = available.find(({ views }) => views.includes(screen));
  return (
    <section className="studio">
      <div className="byline">
        <span>
          Studio / {t("Project", "项目")} <code>{session.project}</code>
        </span>
        <span>
          {session.name}{" "}
          {session.participation && (
            <a className="text-link" href={session.participation}>
              {t("Agent authorization", "Agent 授权")}
            </a>
          )}{" "}
          <button className="outline" onClick={() => leave()}>
            {t("Sign out", "退出")}
          </button>
        </span>
      </div>
      {preview && (
        <details className="preview-build" open>
          <summary>
            {t("Private preview", "私有预览")} · {String(preview.work_package)}{" "}
            · PR #{String(preview.pr)} · {String(preview.data_type)}
          </summary>
          <dl>
            {[
              ["status", t("Backend", "后端")],
              ["freshness", t("Candidate status", "候选状态")],
              ["tested_candidate_sha", t("Tested candidate", "实测候选")],
              ["source_head_sha", t("PR head", "源提交")],
              ["base_sha", t("Base", "基线")],
              ["migration", t("Migration", "迁移版本")],
              ["protocol", t("Protocol", "协议")],
              ["runtime_image", t("Runtime image ID", "运行镜像 ID")],
              ["web_image", t("Web image ID", "Web 镜像 ID")],
              ["updated_at", t("Updated", "更新时间")],
            ].map(([field, label]) => (
              <div key={field}>
                <dt>{label}</dt>
                <dd>
                  <code>{String(preview[field])}</code>
                </dd>
              </div>
            ))}
          </dl>
        </details>
      )}
      <nav className="groups" aria-label={t("Studio sections", "科研空间分区")}>
        {available.map((g) => (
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
      {current && current.views.length > 1 && (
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
      ) : screen === "events" && session.eventAuthorization ? (
        <ResearchEvents
          project={session.project}
          authorization={session.eventAuthorization}
          request={request}
          leave={leave}
        />
      ) : screen === "research_foundation" ? (
        <ResearchFoundation project={session.project} request={request} />
      ) : screen === "executors" ? (
        <ExecutorResources
          request={request}
          canManage={session.manageExecutors}
        />
      ) : (
        <ResearchPage
          key={screen}
          screen={screen}
          request={request}
          position={positions[screen] ?? first}
          move={move}
        />
      )}
    </section>
  );
}
export default function Workbench({
  preferredView,
}: {
  preferredView?: Screen;
}) {
  const { t } = useEssence(),
    [session, setSession] = useState<Session | null>(null),
    [error, setError] = useState<WorkspaceError | null>(null),
    [busy, setBusy] = useState(false);
  const connection = useRef<AbortController | null>(null),
    form = useRef<HTMLFormElement>(null);
  const leave = useCallback((reason?: WorkspaceError) => {
    connection.current?.abort();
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
      connection.current?.abort();
      window.removeEventListener("pagehide", clear);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [leave]);
  async function enter(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    connection.current?.abort();
    const controller = new AbortController();
    connection.current = controller;
    const access = String(new FormData(e.currentTarget).get("access") ?? "");
    setError(null);
    setBusy(true);
    try {
      const r = await query(access, "entry", {}, controller.signal);
      if (controller.signal.aborted) return;
      const views = sessionViews(r);
      if (
        typeof r.identity !== "string" ||
        typeof r.project_id !== "string" ||
        typeof r.landing !== "string" ||
        !views.has(r.landing as Screen)
      )
        throw new WorkspaceError("INVALID_RESPONSE");
      form.current?.reset();
      setSession({
        access,
        preview: isRow(r.preview) ? r.preview : null,
        name: r.identity,
        project: r.project_id,
        landing:
          preferredView && views.has(preferredView)
            ? preferredView
            : (r.landing as Screen),
        review: r.can_review === true,
        publish: r.can_publish === true,
        manageExecutors: r.can_manage_executors === true,
        views,
        eventAuthorization:
          typeof r.event_authorization === "string"
            ? r.event_authorization
            : null,
        signal: controller.signal,
        participation:
          typeof r.participation_url === "string" &&
          r.participation_url.startsWith("https://")
            ? r.participation_url
            : null,
      });
    } catch (err) {
      if (!controller.signal.aborted) setError(failure(err));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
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
        <form ref={form} method="post" onSubmit={enter}>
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
