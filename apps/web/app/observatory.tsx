"use client";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { sections, useEssence, type Section } from "./essence";
import "./observatory.css";

function Curve({ paused }: { paused: boolean }) {
  const { theme } = useEssence();
  const ref = useRef<HTMLCanvasElement>(null),
    time = useRef(0);
  useEffect(() => {
    const canvas = ref.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    let frame = 0,
      last = 0,
      visible = false;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    function draw(now: number) {
      if (!canvas || !ctx) return;
      const w = canvas.clientWidth,
        h = canvas.clientHeight,
        scale = Math.min(devicePixelRatio, 2);
      if (
        canvas.width !== Math.round(w * scale) ||
        canvas.height !== Math.round(h * scale)
      ) {
        canvas.width = Math.round(w * scale);
        canvas.height = Math.round(h * scale);
      }
      ctx.setTransform(scale, 0, 0, scale, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.translate(w / 2, h / 2);
      ctx.rotate(-0.16);
      const animate =
        visible && !document.hidden && !reduced.matches && !paused;
      if (last && animate) time.current += Math.min(now - last, 100) / 1000;
      last = now;
      const phase = (2 * Math.PI * time.current) / 30,
        width = w * 0.9,
        height = Math.min(h * 0.85, width * 0.74);
      ctx.strokeStyle = getComputedStyle(canvas).color;
      for (let j = 0; j < 25; j++) {
        const v = j / 12 - 1;
        ctx.beginPath();
        for (let i = 0; i <= 160; i++) {
          const u = i / 80 - 1,
            envelope = Math.pow(Math.max(0, 1 - u * u), 0.56);
          const x = width * (u * 0.5 + v * 0.047 * envelope),
            spread =
              0.74 + 0.2 * Math.cos(2 * u - 0.9) + 0.07 * Math.sin(3 * u + v);
          const y =
            height *
            (0.22 * Math.sin(2.6 * u + 0.45 + phase) +
              0.11 * Math.sin(5.4 * u - 0.4 * v - phase) +
              v * 0.47 * envelope * spread +
              0.09 * Math.sin(v * 2.7 + u * 2.7) * envelope);
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.globalAlpha = 0.22 + 0.45 * (1 - Math.abs(v));
        ctx.lineWidth = j === 12 ? 1.15 : 0.73;
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
      if (animate) frame = requestAnimationFrame(draw);
    }
    function restart() {
      cancelAnimationFrame(frame);
      last = 0;
      draw(performance.now());
    }
    const intersection = new IntersectionObserver(([e]) => {
      visible = e.isIntersecting;
      restart();
    });
    intersection.observe(canvas);
    const resize = new ResizeObserver(restart);
    resize.observe(canvas);
    reduced.addEventListener("change", restart);
    document.addEventListener("visibilitychange", restart);
    restart();
    return () => {
      cancelAnimationFrame(frame);
      intersection.disconnect();
      resize.disconnect();
      reduced.removeEventListener("change", restart);
      document.removeEventListener("visibilitychange", restart);
    };
  }, [paused, theme]);
  return <canvas className="curve" ref={ref} aria-hidden="true" />;
}
const copy = {
  explore: [
    "Research space",
    "研究空间",
    "Explore published relationships, versions and sources.",
    "查阅已公开的关系、版本与来源。",
  ],
  discoveries: [
    "Research findings",
    "研究发现",
    "Published judgments describe what was observed, under which conditions, and what remains uncertain.",
    "已发布的判断记录观察结果、适用条件和仍待验证的问题。",
  ],
  research: [
    "Questions worth testing",
    "值得验证的问题",
    "Follow the questions and competing explanations that guide a study.",
    "从研究问题及其竞争解释了解一项研究。",
  ],
  methods: [
    "From questions to evidence",
    "从问题到证据",
    "How Eureka tests explanations and preserves what each result can support.",
    "了解 Eureka 如何检验解释，并记录每项结果的适用范围。",
  ],
  network: [
    "A network for inquiry",
    "开放科研协作网络",
    "Participation is bounded by explicit authorization.",
    "参与须有明确的授权范围。",
  ],
  participate: [
    "Take part in the exploration",
    "参与智能探索",
    "Understand the scope before connecting an execution client.",
    "接入执行客户端前，先核对授权范围。",
  ],
  about: [
    "An observatory for intelligence",
    "智能探索观测站",
    "Eureka studies evidence and potential mechanisms of general intelligence.",
    "Eureka 探索通用智能的实证线索与潜在机制。",
  ],
} as const;
const notes = {
  methods: [
    [
      "Freeze the study",
      "冻结研究条件",
      "Preserve the protocol, configuration, scoring rules and sample window before interpreting a result.",
      "在解释结果前，固定研究协议、配置、评分准则与样本窗口。",
    ],
    [
      "Look for counterexamples",
      "寻找反例",
      "Record competing explanations, failed predictions and the conditions under which results cannot be compared.",
      "记录竞争解释、失败预测与结果不可比的条件。",
    ],
    [
      "Confirm independently",
      "独立复验",
      "Separate exploratory observations from confirmation on independent samples. Keep the denominator and provenance with each judgment.",
      "区分探索观察和独立样本确认；每个判断保留分母与来源。",
    ],
  ],
  network: [
    [
      "Participants",
      "参与主体",
      "A participant sees the tasks and materials covered by their grant.",
      "参与者可查看其授权覆盖的任务和材料。",
    ],
    [
      "Controlled execution",
      "受控执行",
      "Executors work under scoped leases and resource limits. Public network statistics are unavailable in this preview.",
      "执行器受租约、材料范围与资源限额约束。当前预览尚无公开网络统计。",
    ],
  ],
  participate: [
    [
      "Scope and duration",
      "范围与时限",
      "Review the project, identity, tools and whether permission is one-time or time-limited.",
      "核对项目、身份、工具以及一次性或限时模式。",
    ],
    [
      "Materials and budget",
      "材料与预算",
      "Confirm allowed inputs, the destination of outputs and limits for each resource.",
      "确认允许的输入、输出目的地和各资源的独立限额。",
    ],
    [
      "Stopping participation",
      "停止参与",
      "Use the authorized host to stop or revoke access. Public registration is closed.",
      "通过授权宿主停止参与或撤权。当前未开放公共注册。",
    ],
  ],
  about: [
    [
      "Research mission",
      "研究使命",
      "Eureka investigates reproducible observations and testable explanations. It does not train large models or presume a scientific conclusion.",
      "Eureka 研究可复现的观察与可检验的解释，不训练大型模型，不预设科学结论。",
    ],
    [
      "A record open to revision",
      "可修正的研究记录",
      "Keep versions, sources and independent reviews so findings can be challenged, corrected or withdrawn.",
      "保留版本、来源和独立审查，使研究判断能被质疑、更正或撤回。",
    ],
  ],
} as const;
function Empty() {
  const { t } = useEssence();
  return (
    <div className="empty" role="status">
      {t(
        "Public research data is not connected in this private preview.",
        "当前私有预览尚未接入公开研究数据。",
      )}
    </div>
  );
}
export function Home() {
  const { t, paused, pause } = useEssence();
  return (
    <>
      <section className="hero">
        <div className="hero-copy">
          <p className="eyebrow">
            {t("An open research initiative", "开放科研计划")}
          </p>
          <h2>
            {t("Intelligence,", "智能，")}
            <br />
            {t("under exploration.", "正在探索。")}
          </h2>
          <p className="lede">
            {t(
              "A shared observatory searching for evidence and mechanisms of general intelligence. Follow the questions, the experiments, and the evidence as they evolve.",
              "一个共同探索通用智能实证线索与潜在机制的观测站。追踪问题、实验，以及不断演化的证据。",
            )}
          </p>
          <div className="hero-actions">
            <Link className="primary" href="/explore">
              {t("Enter the observatory", "进入观测站")} →
            </Link>
            <Link href="/methods">{t("How it works", "研究方法")} ↗</Link>
          </div>
        </div>
        <Curve paused={paused} />
        <div className="hero-foot">
          <span>{t("Private preview", "私有预览")}</span>
          <button aria-pressed={paused} onClick={pause}>
            {paused
              ? t("Resume motion", "恢复动效")
              : t("Pause motion", "暂停动效")}
          </button>
        </div>
      </section>
      <div className="home-sections">
        {(["discoveries", "methods", "participate", "about"] as const).map(
          (id) => (
            <section className="wrap editorial" key={id}>
              <div>
                <p className="eyebrow">{t(sections[id][0], sections[id][1])}</p>
                <h2>
                  <Link href={"/" + id}>{t(copy[id][0], copy[id][1])} ↗</Link>
                </h2>
              </div>
              <div>
                <p>{t(copy[id][2], copy[id][3])}</p>
                {id === "discoveries" && <Empty />}
              </div>
            </section>
          ),
        )}
      </div>
    </>
  );
}
export function PublicPage({ id }: { id: Section }) {
  const { t } = useEssence(),
    [mode, setMode] = useState(0);
  const page = copy[id];
  return (
    <article className="wrap public-page">
      <p className="eyebrow">
        {t("Intelligence Observatory", "智能探索观测站")}
      </p>
      <h1>{t(page[0], page[1])}</h1>
      <p className="lede">{t(page[2], page[3])}</p>
      {id === "explore" ? (
        <>
          <div className="switcher">
            {[
              ["Graph", "图谱"],
              ["Timeline", "时间线"],
              ["Equivalent table", "等价表"],
            ].map(([en, zh], i) => (
              <button
                key={en}
                aria-pressed={mode === i}
                onClick={() => setMode(i)}
              >
                {t(en, zh)}
              </button>
            ))}
          </div>
          <section
            className={"public-empty mode-" + mode}
            aria-label={t("Published records", "公开记录")}
          >
            <Empty />
          </section>
        </>
      ) : id === "discoveries" || id === "research" ? (
        <div className="rule">
          <Empty />
        </div>
      ) : (
        <div className="reading rows">
          {notes[id].map(([en, zh, body, cn]) => (
            <section key={en} className="row">
              <h2>{t(en, zh)}</h2>
              <p>{t(body, cn)}</p>
            </section>
          ))}
        </div>
      )}
      <div className="hero-actions further">
        {id === "participate" ? (
          <Link className="primary" href="/studio">
            {t("Enter private Studio", "进入私有科研空间")} →
          </Link>
        ) : (
          <Link
            className="text-link"
            href={id === "methods" ? "/research" : "/methods"}
          >
            {id === "methods"
              ? t(...sections.research)
              : t(...sections.methods)}{" "}
            →
          </Link>
        )}
        {id === "network" && (
          <Link href="/participate">{t(...sections.participate)} →</Link>
        )}
      </div>
    </article>
  );
}
