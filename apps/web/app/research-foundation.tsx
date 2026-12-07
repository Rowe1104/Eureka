import { useEffect, useRef, useState } from "react";
import { isRow } from "./data";
import { useEssence } from "./essence";
import { readFoundation, sameRecord, type Version } from "./foundation-reads";
import {
  failure,
  message,
  type RequestView,
  type WorkspaceError,
} from "./messages";
import { Fields, Grid } from "./presentation";

const kinds: Record<string, [string, string]> = {
  program: ["Program", "研究计划"],
  research_unit: ["Research question", "研究问题"],
  mechanism_hypothesis: ["Mechanism hypothesis", "机制假设"],
  context_manifest: ["Context manifest", "上下文清单"],
  hypothesis_review: ["Hypothesis review", "假设审查"],
  experiment_plan: ["Experiment plan", "实验方案"],
  research_manifest: ["Frozen research manifest", "冻结研究 Manifest"],
  evidence_profile: ["Evidence requirements", "证据要求"],
  research_finding: ["Research finding", "研究成果"],
};

function RecordPayload({
  record,
  caption,
}: {
  record: Version;
  caption: string;
}) {
  const { t } = useEssence();
  const { alternatives, ...fields } = record.payload;
  if (
    record.kind !== "mechanism_hypothesis" ||
    !Array.isArray(alternatives) ||
    !alternatives.every(
      (alternative) =>
        isRow(alternative) &&
        typeof alternative.explanation === "string" &&
        typeof alternative.prediction === "string",
    )
  ) {
    return <Fields row={record.payload} caption={caption} />;
  }
  return (
    <>
      <Fields row={fields} caption={caption} />
      <Grid
        rows={alternatives}
        keys={["explanation", "prediction"]}
        caption={t("Competing explanations", "竞争解释")}
      />
    </>
  );
}

export function ResearchFoundation({
  request,
  project,
}: {
  request: RequestView;
  project: string;
}) {
  const [goal, setGoal] = useState<string>();
  return (
    <FoundationView
      key={goal ?? "goals"}
      {...{ request, project, goal, setGoal }}
    />
  );
}

function FoundationView({
  request,
  project,
  goal,
  setGoal,
}: {
  request: RequestView;
  project: string;
  goal?: string;
  setGoal: (goal: string | undefined) => void;
}) {
  const { t } = useEssence();
  const [read, setRead] = useState({ count: 1, locate: null as string | null });
  const [trail, setTrail] = useState<string[]>([]);
  const [data, setData] = useState<Awaited<
    ReturnType<typeof readFoundation>
  > | null>(null);
  const [error, setError] = useState<WorkspaceError | null>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  const focused = useRef<string | undefined>(undefined);
  const versionRef = trail.at(-1);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const response = await readFoundation(
          request,
          project,
          goal,
          read.count,
          read.locate,
          controller.signal,
        );
        if (controller.signal.aborted) return;
        setData(response);
        setError(null);
      } catch (err) {
        if (controller.signal.aborted) return;
        setData(null);
        setError(failure(err));
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 15_000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [request, project, goal, read]);

  const selected = versionRef ? data?.records.get(versionRef) : undefined;
  useEffect(() => {
    const key =
      selected?.version_ref ?? (data && !versionRef ? goal : undefined);
    if (key && key !== focused.current) heading.current?.focus();
    focused.current = key;
  }, [data, goal, selected, versionRef]);

  function open(ref: string) {
    setTrail((old) => [...old, ref]);
    setRead({ count: data?.pages ?? 1, locate: ref });
  }

  function back() {
    if (!versionRef) return setGoal(undefined);
    setTrail(trail.slice(0, -1));
    setRead({ count: data?.pages ?? 1, locate: trail.at(-2) ?? null });
  }

  function kindLabel(kind: string) {
    const label = kinds[kind];
    return label ? t(...label) : kind;
  }

  function recordLabel(record: Version) {
    const summary =
      record.payload.question ??
      record.payload.mechanism ??
      record.payload.summary;
    return (
      <>
        {kindLabel(record.kind)} · {t("Revision", "修订")} {record.revision}
        {record.withdrawn && <> · {t("Withdrawn", "已撤回")}</>}
        {typeof summary === "string" && <> · {summary}</>}
      </>
    );
  }

  function versionList(records: Version[]) {
    return (
      <ul className="relations">
        {records.map((record) => (
          <li key={record.version_ref}>
            <button className="link" onClick={() => open(record.version_ref)}>
              {recordLabel(record)}
            </button>
          </li>
        ))}
      </ul>
    );
  }

  const records = data ? [...data.records.values()] : [];
  const revisions = selected
    ? records
        .filter(
          (r) =>
            sameRecord(r, selected) && r.version_ref !== selected.version_ref,
        )
        .sort((a, b) => b.revision - a.revision)
    : [];
  const related = selected
    ? records.filter((r) =>
        r.links.some((link) => link.version_ref === selected.version_ref),
      )
    : [];

  return (
    <>
      <div className="tools">
        {goal && (
          <button onClick={back}>
            {versionRef
              ? t("Back", "返回")
              : t("Back to goals", "返回目标列表")}
          </button>
        )}
        <button
          onClick={() => {
            setData(null);
            setError(null);
            setRead({ count: 1, locate: versionRef ?? null });
          }}
        >
          {t("Refresh to latest", "刷新到最新")}
        </button>
      </div>
      {error ? (
        <p role="alert">{message(error, t)}</p>
      ) : !data ? (
        <p role="status">
          {t("Reading authorized data…", "正在读取授权数据…")}
        </p>
      ) : !goal ? (
        data.goals.length ? (
          <ol className="timeline">
            {data.goals.map((item) => (
              <li key={item.goal_ref}>
                <button className="link" onClick={() => setGoal(item.goal_ref)}>
                  {item.title}
                </button>
              </li>
            ))}
          </ol>
        ) : (
          <p role="status">
            {t(
              "No accessible goals on these pages.",
              "这些分页内暂无可见目标。",
            )}
          </p>
        )
      ) : (
        <>
          <h2>{data.title}</h2>
          <p>
            <code>{goal}</code>
          </p>
          {selected ? (
            <>
              <h3 tabIndex={-1} ref={heading}>
                {recordLabel(selected)}
              </h3>
              <Fields
                row={{
                  record_id: selected.record_id,
                  version_ref: selected.version_ref,
                  sha256: selected.sha256,
                  actor_ref: selected.actor_ref,
                  recorded_at: selected.recorded_at,
                  source_refs: selected.source_refs,
                }}
              />
              <RecordPayload
                record={selected}
                caption={kindLabel(selected.kind)}
              />
              {selected.links.length > 0 && (
                <>
                  <h4>{t("Pinned versions", "固定版本引用")}</h4>
                  <ul>
                    {selected.links.map((link) => {
                      const target = data.records.get(link.version_ref);
                      return (
                        <li key={`${link.role}:${link.version_ref}`}>
                          {target || data.more ? (
                            <button
                              className="link"
                              onClick={() => open(link.version_ref)}
                            >
                              {target
                                ? recordLabel(target)
                                : kindLabel(link.role)}{" "}
                              · {link.version_ref}
                            </button>
                          ) : (
                            <>
                              {kindLabel(link.role)} ·{" "}
                              <code>{link.version_ref}</code> ·{" "}
                              {t("Version unavailable", "版本不可见")}
                            </>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </>
              )}
              {related.length > 0 && (
                <>
                  <h4>
                    {t("References to this version", "引用此精确版本的记录")}
                  </h4>
                  {versionList(related)}
                </>
              )}
              {revisions.length > 0 && (
                <>
                  <h4>{t("Other revisions", "其他修订")}</h4>
                  {versionList(revisions)}
                </>
              )}
              {selected.kind === "research_manifest" && (
                <>
                  <h4>{t("Run receipts", "运行回执")}</h4>
                  {data.receipts.some(
                    (receipt) => receipt.manifest_version_ref === versionRef,
                  ) ? (
                    data.receipts
                      .filter(
                        (receipt) =>
                          receipt.manifest_version_ref === versionRef,
                      )
                      .map((receipt) => (
                        <Fields
                          key={receipt.receipt_ref}
                          row={receipt}
                          caption={t("Receipt", "回执")}
                        />
                      ))
                  ) : (
                    <p>
                      {data.more
                        ? t(
                            "No receipts on loaded pages.",
                            "已加载分页内暂无回执。",
                          )
                        : t("No accessible run receipts.", "无可见运行回执。")}
                    </p>
                  )}
                </>
              )}
            </>
          ) : versionRef ? (
            <p role="status">
              {data.more && read.locate === versionRef
                ? t("Locating exact version…", "正在定位精确版本…")
                : t("Version unavailable.", "版本不可见。")}
            </p>
          ) : (
            <>
              <h3 ref={heading} tabIndex={-1}>
                {t("Research records", "研究记录")}
              </h3>
              {!records.length && (
                <p role="status">
                  {t(
                    "No accessible research records for this goal.",
                    "此目标下暂无可见研究记录。",
                  )}
                </p>
              )}
              {!data.more &&
                !records.some(
                  (record) => record.kind === "research_manifest",
                ) && (
                  <p>
                    {t(
                      "No accessible frozen manifest.",
                      "无可见冻结 Manifest。",
                    )}
                  </p>
                )}
              {Object.keys(kinds).map((kind) => {
                const matches = records.filter(
                  (record) => record.kind === kind,
                );
                return (
                  matches.length > 0 && (
                    <section key={kind}>
                      <h4>{kindLabel(kind)}</h4>
                      {versionList(matches)}
                    </section>
                  )
                );
              })}
              {versionList(
                records.filter((r) => !Object.hasOwn(kinds, r.kind)),
              )}
            </>
          )}
        </>
      )}
      {data?.more && (
        <button
          className="outline"
          onClick={() =>
            setRead({ count: data.pages + 1, locate: versionRef ?? null })
          }
        >
          {t("Load more", "加载更多")}
        </button>
      )}
    </>
  );
}
