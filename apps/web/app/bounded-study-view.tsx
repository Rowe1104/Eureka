import type { boundedStudyFor } from "./bounded-study";
import { useEssence } from "./essence";
import { Fields, Grid } from "./presentation";

type Study = NonNullable<ReturnType<typeof boundedStudyFor>>;

export function useStudyEventLabel() {
  const { t } = useEssence();
  const labels = {
    observed: t("Observation recorded", "已记录观测"),
    proposed: t("Question and predictions generated", "已生成问题与预测"),
    judged: t("Predictions tested", "已检验预测"),
    waiting: t("Durable wait", "持久等待"),
    orca_turn: t("Orca Codex submission", "Orca Codex 提交"),
    measurement_reserved: t("Program intervention reserved", "已预留程序干预"),
  };
  return (event: Study["event"]) =>
    event ? labels[event] : t("Study details unavailable", "研究详情暂缺");
}

function OrcaTurn({ orca }: { orca: NonNullable<Study["orca"]> }) {
  const { t } = useEssence();
  const { permission, turn } = orca;
  const unknown = t("Unknown", "未知");
  const states = {
    not_submitted: t("Not submitted", "未提交"),
    reserved: t("Submission slot reserved", "已预留提交名额"),
    submitted: t("Submission confirmed", "提交已确认"),
    answered: t("Answer recorded", "已记录回答"),
    send_unknown: t("Submission outcome unknown", "提交结果不明"),
    timed_out: t("Timed out", "已超时"),
    stopped: t("Stopped", "已停止"),
  };
  const stopOutcomes = {
    not_needed: t("Not needed", "无需停止"),
    confirmed: t("Stop confirmed", "停止已确认"),
    unknown,
  };
  return (
    <>
      <Fields
        caption={t("Orca Codex submission", "Orca Codex 提交")}
        row={{
          authority: permission.authority,
          parent_authority: permission.parent_authority,
          scope:
            permission.scope === "one_private_study"
              ? t("Private study", "私有研究")
              : permission.scope && t("Shared trial", "全局试跑"),
          channel: permission.channel && "Orca Codex",
          submission_state: turn.state ? states[turn.state] : unknown,
          slots_consumed: turn.slots_consumed ?? unknown,
          confirmed_submissions: turn.confirmed_submissions ?? unknown,
          submission_limit: permission.submission_limit ?? unknown,
          submission_window: permission.time_limit_seconds
            ? t("30 minutes", "30 分钟")
            : unknown,
          deadline: permission.deadline ?? unknown,
          reserved_at: turn.reserved_at,
          ended_at: turn.ended_at,
          stop_outcome: turn.stop_outcome && stopOutcomes[turn.stop_outcome],
        }}
      />
      <Fields
        caption={t("Whole-turn usage", "整轮用量")}
        row={{
          input_tokens: turn.usage.input_tokens ?? unknown,
          cached_input_tokens: turn.usage.cached_input_tokens ?? unknown,
          output_tokens: turn.usage.output_tokens ?? unknown,
          reasoning_output_tokens:
            turn.usage.reasoning_output_tokens ?? unknown,
          backend_requests: turn.usage.backend_requests ?? unknown,
          incremental_cost: turn.usage.incremental_cost ?? unknown,
        }}
      />
      <Fields
        caption={t("Turn receipt provenance", "单轮回执来源")}
        row={turn.source}
      />
    </>
  );
}

export function BoundedStudyView({ study }: { study: Study }) {
  const { t } = useEssence();
  const eventLabel = useStudyEventLabel();
  const { orca, permission, receipt } = study;
  const unknown = t("Unknown", "未知");
  const permissionLabels = {
    blocked: t("Blocked", "已阻断"),
    engineering_only: t("Engineering only", "仅工程验证"),
    covered: t("Covered", "已有授权覆盖"),
  };
  const dispositionLabels = {
    not_sent: t("Not sent", "未发送"),
    settled: t("Settled", "已结算"),
    unknown: t("Unreconciled", "待对账"),
  };
  const verdictLabels = {
    primary_only: t(
      "Only the primary prediction matched",
      "仅主预测与观测相符",
    ),
    rival_only: t(
      "Only the competing prediction matched",
      "仅竞争预测与观测相符",
    ),
    neither: t("Neither prediction matched", "两项预测均与观测不符"),
  };
  const orderLabels = {
    ascending: t("Ascending", "升序"),
    descending: t("Descending", "降序"),
    adjacent_swap: t("Last adjacent pair swapped", "末尾相邻两项交换"),
  };
  function orderLabel(order: keyof typeof orderLabels | undefined) {
    return order && orderLabels[order];
  }
  return (
    <>
      <Fields
        caption={t("Bounded study", "有界研究")}
        row={{
          subject:
            study.subject &&
            t(
              "Integer insertion sort (integer-insertion-sort@1)",
              "整数插入排序（integer-insertion-sort@1）",
            ),
          schema_version: study.schema_version,
          run_ref: study.run_ref,
          round_number: study.round_number,
          study_event: eventLabel(study.event),
        }}
      />
      {study.observations.length > 0 && (
        <Grid
          rows={study.observations.map(({ order, ...reading }) => ({
            length: reading.length,
            input_order: orderLabel(order),
            comparisons: reading.comparisons,
          }))}
          keys={["length", "input_order", "comparisons"]}
          caption={t("Observed key comparisons", "实测关键字比较次数")}
        />
      )}
      {study.proposal && (
        <Fields
          caption={t("Question and competing predictions", "问题与竞争预测")}
          row={{
            question: study.proposal.question,
            length: study.proposal.length,
            input_order: orderLabel(study.proposal.order),
            explanation: study.proposal.explanation,
            predicted: study.proposal.predicted,
            rival: study.proposal.rival,
            rival_predicted: study.proposal.rival_predicted,
            falsifier: study.proposal.falsifier,
          }}
        />
      )}
      {study.actual && (
        <Fields
          caption={t("Measured result and judgment", "实测结果与判断")}
          row={{
            length: study.actual.length,
            input_order: orderLabel(study.actual.order),
            comparisons: study.actual.comparisons,
            verdict: study.verdict && verdictLabels[study.verdict],
          }}
        />
      )}
      {study.waiting && (
        <Fields caption={t("Durable wait", "持久等待")} row={study.waiting} />
      )}
      {orca && <OrcaTurn orca={orca} />}
      {study.followup && (
        <Fields
          caption={t(
            "Previous result and experiment choice",
            "前次实测与后继实验选择",
          )}
          row={study.followup}
        />
      )}
      {permission && (
        <Fields
          caption={t(
            "Authorization and shared meter at this event",
            "本事件的授权与跨恢复累计用量",
          )}
          row={{
            authority: permission.authority,
            authorization_status: permission.status
              ? permissionLabels[permission.status]
              : unknown,
            grant_ref: permission.grant_ref,
            calls_used: permission.calls_used ?? unknown,
            call_limit: permission.call_limit,
            time_limit_seconds: permission.time_limit_seconds,
            deadline: permission.deadline ?? unknown,
          }}
        />
      )}
      {receipt && (
        <Fields
          caption={t("Model request receipt", "模型请求回执")}
          row={{
            ...receipt,
            channel:
              receipt.channel === "product_gpt"
                ? t("Product GPT channel", "真实产品 GPT 通道")
                : receipt.channel === "engineering_double"
                  ? t("Engineering double", "工程替身")
                  : unknown,
            disposition: receipt.disposition
              ? dispositionLabels[receipt.disposition]
              : unknown,
            input_tokens: receipt.input_tokens ?? unknown,
            output_tokens: receipt.output_tokens ?? unknown,
            incremental_cost: receipt.incremental_cost ?? unknown,
          }}
        />
      )}
    </>
  );
}
