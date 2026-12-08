import { isRow, type Row } from "./data";
import type { Version } from "./foundation-reads";

function object(value: unknown): Row {
  return isRow(value) ? value : {};
}

function string(value: unknown) {
  return typeof value === "string" && value.trim() ? value : undefined;
}

function count(value: unknown, max = Number.MAX_SAFE_INTEGER, min = 0) {
  return typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value >= min &&
    value <= max
    ? value
    : undefined;
}

function choice<const T extends readonly string[]>(value: unknown, choices: T) {
  return choices.find((candidate) => candidate === value) as
    T[number] | undefined;
}

function trial(value: unknown) {
  const row = object(value);
  return {
    length: count(row.length, 16, 2),
    order: choice(row.order, ["ascending", "descending", "adjacent_swap"]),
  };
}

function reading(value: unknown) {
  const row = object(value);
  return { ...trial(row.trial), comparisons: count(row.comparisons, 120) };
}

function proposal(value: unknown) {
  const row = object(value);
  return {
    ...trial(row.trial),
    question: string(row.question),
    explanation: string(row.explanation),
    predicted: count(row.predicted, 120),
    rival: string(row.rival),
    rival_predicted: count(row.rival_predicted, 120),
    falsifier: string(row.falsifier),
  };
}

function receipt(value: unknown) {
  if (!isRow(value)) return;
  const disposition = choice(value.disposition, [
    "not_sent",
    "settled",
    "unknown",
  ]);
  return {
    channel: choice(value.channel, ["product_gpt", "engineering_double"]),
    disposition,
    request_ref: string(value.request_ref),
    model: string(value.model),
    account_ref: string(value.account_ref),
    coverage_ref: string(value.coverage_ref),
    provider_receipt_ref: string(value.provider_receipt_ref),
    input_tokens: count(value.input_tokens),
    output_tokens: count(value.output_tokens),
    incremental_cost:
      disposition === "settled" || disposition === "not_sent"
        ? count(value.incremental_cost, 0)
        : undefined,
  };
}

function digest(value: unknown) {
  return typeof value === "string" && /^[a-f0-9]{64}$/.test(value)
    ? value
    : undefined;
}

function turnReceipt(value: unknown) {
  const turn = object(value);
  const usage = object(turn.usage);
  return {
    state: choice(turn.state, [
      "not_submitted",
      "reserved",
      "submitted",
      "answered",
      "send_unknown",
      "timed_out",
      "stopped",
    ]),
    slots_consumed: count(turn.slots_consumed, 1),
    confirmed_submissions: count(turn.confirmed_submissions, 1),
    stop_outcome: choice(turn.stop_outcome, [
      "not_needed",
      "confirmed",
      "unknown",
    ]),
    reserved_at: string(turn.reserved_at),
    ended_at: string(turn.ended_at),
    source: {
      request_ref: string(turn.request_ref),
      coverage_ref: string(turn.coverage_ref),
      actual_model: string(turn.actual_model),
      orca_session_ref: string(turn.orca_session_ref),
      orca_terminal_ref: string(turn.orca_terminal_ref),
      thread_ref: string(turn.thread_ref),
      turn_ref: string(turn.turn_ref),
      request_sha256: digest(turn.request_sha256),
      response_sha256: digest(turn.response_sha256),
    },
    usage: {
      input_tokens: count(usage.input_tokens),
      cached_input_tokens: count(usage.cached_input_tokens),
      output_tokens: count(usage.output_tokens),
      reasoning_output_tokens: count(usage.reasoning_output_tokens),
      backend_requests: count(usage.backend_requests),
      incremental_cost: count(usage.incremental_cost, 0),
    },
  };
}

export function hasBoundedStudy(record: Version) {
  return Object.hasOwn(record.payload, "bounded_study");
}

// Keep legacy records usable and project only the fields from the supported contract.
export function boundedStudyFor(record: Version) {
  const study = object(record.payload.bounded_study);
  const schema_version = choice(study.schema_version, [
    "bounded-study@1",
    "bounded-study@2",
    "bounded-study@3",
  ]);
  if (record.kind !== "context_manifest" || !schema_version) return;
  const twoRounds = schema_version === "bounded-study@3";
  const productTurn = schema_version === "bounded-study@2" || twoRounds;
  const permission = object(study.permission);
  const detail = object(study.detail);
  const window = {
    time_limit_seconds:
      permission.time_limit_seconds === 1800 ? 1800 : undefined,
    deadline: string(permission.deadline),
  };
  const event = choice(detail.event, [
    "observed",
    "proposed",
    "judged",
    "waiting",
    ...(productTurn ? ["orca_turn" as const] : []),
    ...(twoRounds ? ["measurement_reserved" as const] : []),
  ]);
  const judgment = object(detail.judgment);
  return {
    schema_version,
    subject: choice(study.subject, ["integer-insertion-sort@1"]),
    run_ref: string(study.run_ref),
    previous_version_ref: string(study.previous_version_ref),
    round_number: count(
      study.round_number,
      twoRounds ? 2 : productTurn ? 1 : 8,
    ),
    followup:
      twoRounds && isRow(study.prior_result)
        ? {
            measured_version: string(study.prior_result.measured_version),
            frozen_version: string(study.prior_result.frozen_version),
            source_sha256: digest(study.prior_result.source_sha256),
            prior_comparisons: reading(study.prior_result.actual).comparisons,
            rationale: string(study.rationale),
          }
        : undefined,
    orca: productTurn
      ? {
          permission: {
            authority: choice(
              permission.authority,
              twoRounds ? ["WP04-132"] : ["C1-130-e1529"],
            ),
            parent_authority: choice(permission.parent_authority, ["C1-129"]),
            channel: choice(permission.channel, ["orca_codex"]),
            scope: choice(
              permission.scope,
              twoRounds ? ["one_private_study"] : ["global_trial"],
            ),
            submission_limit: count(
              permission.submission_limit,
              twoRounds ? 2 : 1,
              twoRounds ? 2 : 1,
            ),
            ...window,
          },
          turn: turnReceipt(study.turn),
        }
      : undefined,
    permission: productTurn
      ? undefined
      : {
          authority: choice(permission.authority, ["C1-129"]),
          status: choice(permission.status, [
            "blocked",
            "engineering_only",
            "covered",
          ]),
          grant_ref: string(permission.grant_ref),
          calls_used: count(permission.calls_used, 8),
          call_limit: permission.call_limit === 8 ? 8 : undefined,
          ...window,
        },
    event,
    observations:
      event === "observed" && Array.isArray(detail.observations)
        ? detail.observations.filter(isRow).map(reading)
        : [],
    proposal:
      event === "proposed"
        ? proposal(detail.proposal)
        : event === "judged"
          ? proposal(judgment.proposal)
          : undefined,
    actual: event === "judged" ? reading(judgment.actual) : undefined,
    verdict:
      event === "judged"
        ? choice(judgment.verdict, ["primary_only", "rival_only", "neither"])
        : undefined,
    waiting:
      event === "waiting"
        ? {
            reason: string(detail.reason),
            restart_condition: string(detail.restart_condition),
          }
        : undefined,
    receipt:
      event === "waiting" || event === "proposed"
        ? receipt(detail.receipt)
        : undefined,
  };
}
