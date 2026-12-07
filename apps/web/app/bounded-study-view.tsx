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
  };
  return (event: Study["event"]) =>
    event ? labels[event] : t("Study details unavailable", "研究详情暂缺");
}

export function BoundedStudyView({ study }: { study: Study }) {
  const { t } = useEssence();
  const eventLabel = useStudyEventLabel();
  const { permission, receipt } = study;
  const { status, ...meter } = permission;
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
      <Fields
        caption={t(
          "Authorization and shared meter at this event",
          "本事件的授权与跨恢复累计用量",
        )}
        row={{
          ...meter,
          authorization_status: status ? permissionLabels[status] : unknown,
          calls_used: permission.calls_used ?? unknown,
          deadline: permission.deadline ?? unknown,
        }}
      />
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
