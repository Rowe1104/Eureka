import { isRow, type Row } from "./data";
import { WorkspaceError, type RequestView } from "./messages";

export type Goal = {
  goal_ref: string;
  title: string;
  program_version_ref: string | null;
};
type Link = { role: string; version_ref: string };
export type Version = {
  kind: string;
  record_id: string;
  version_ref: string;
  revision: number;
  sha256: string;
  actor_ref: string;
  recorded_at: string;
  source_refs: Row[];
  payload: Row;
  withdrawn: boolean;
  links: Link[];
};
export type Receipt = {
  manifest_version_ref: string;
  receipt_ref: string;
  recorded_at: string;
  payload: Row;
};

function invalid(): never {
  throw new WorkspaceError("INVALID_RESPONSE");
}

function strings<T extends string>(
  row: Row,
  ...fields: T[]
): row is Row & Record<T, string> {
  return fields.every(
    (field) => typeof row[field] === "string" && row[field] !== "",
  );
}

function isGoal(row: unknown): row is Goal {
  return (
    isRow(row) &&
    strings(row, "goal_ref", "title") &&
    (row.program_version_ref === null || strings(row, "program_version_ref"))
  );
}

type Discovery = {
  engine_version: string;
  mode: "offline_synthetic";
  actual_cost: 0 | null;
  status: "candidate" | "rejected" | "waiting";
  barrier: {
    category: string;
    reason: string;
    restart_condition: string;
  } | null;
};

function isDiscovery(value: unknown): value is Discovery {
  if (!isRow(value)) return false;
  const { actual_cost, barrier, mode, status } = value;
  return (
    strings(value, "engine_version") &&
    mode === "offline_synthetic" &&
    (status === "candidate" || status === "rejected" || status === "waiting") &&
    (actual_cost === null || actual_cost === 0) &&
    (barrier === null ||
      (isRow(barrier) &&
        strings(barrier, "category", "reason", "restart_condition")))
  );
}

export function discoveryFor(record: Version): Discovery | undefined {
  const { discovery } = record.payload;
  if (record.kind !== "context_manifest" || discovery === undefined) return;
  if (!isDiscovery(discovery)) invalid();
  return discovery;
}

function optionalDetails(value: unknown): Row | undefined {
  if (value === undefined || value === null) return;
  if (!isRow(value)) invalid();
  return Object.keys(value).length ? value : undefined;
}

export function counterPanelFor(record: Version) {
  if (record.kind !== "experiment_plan") return;
  const panel = optionalDetails(record.payload.counter_panel);
  if (!panel) return;
  const { assignments, ...fields } = panel;
  return { fields, assignments: rows(assignments, isRow) };
}

export function counterResultFor(receipt: Receipt) {
  const result = optionalDetails(receipt.payload.counter_result);
  if (!result) return;
  const { observations, ...fields } = result;
  if (result.manifest_ref !== receipt.manifest_version_ref) invalid();
  return { fields, observations: rows(observations, isRow) };
}

function isVersion(row: unknown): row is Version {
  return (
    isRow(row) &&
    strings(
      row,
      "kind",
      "record_id",
      "version_ref",
      "sha256",
      "actor_ref",
      "recorded_at",
    ) &&
    typeof row.revision === "number" &&
    Number.isSafeInteger(row.revision) &&
    row.revision >= 1 &&
    typeof row.withdrawn === "boolean" &&
    isRow(row.payload) &&
    row.payload.kind === row.kind &&
    Array.isArray(row.source_refs) &&
    row.source_refs.every(
      (source) =>
        isRow(source) &&
        strings(source, "id", "sha256", "visibility") &&
        (typeof source.version === "string" ||
          Number.isSafeInteger(source.version)),
    ) &&
    Array.isArray(row.links) &&
    row.links.every(
      (link) => isRow(link) && strings(link, "role", "version_ref"),
    )
  );
}

function isReceipt(row: unknown): row is Receipt {
  return (
    isRow(row) &&
    strings(row, "manifest_version_ref", "receipt_ref", "recorded_at") &&
    isRow(row.payload)
  );
}

function rows<T>(value: unknown, validate: (row: unknown) => row is T): T[] {
  if (!Array.isArray(value) || !value.every(validate)) invalid();
  return value;
}

export async function readFoundation(
  request: RequestView,
  project: string,
  goal: string | undefined,
  count: number,
  locate: string | null,
  signal: AbortSignal,
) {
  const goals = new Map<string, Goal>();
  const records = new Map<string, Version>();
  const receipts = new Map<string, Receipt>();
  const cursors = new Set<string>();
  let title = "";
  let cursor: string | null = null;
  do {
    const data = await request(
      "research_foundation",
      {
        ...(goal && { ref: goal }),
        ...(cursor && { cursor }),
      },
      signal,
    );
    signal.throwIfAborted();
    if (data.project_id !== project) invalid();
    if (goal) {
      if (data.goal_ref !== goal || !strings(data, "title")) invalid();
      title = data.title;
      for (const record of rows(data.records, isVersion)) {
        discoveryFor(record);
        counterPanelFor(record);
        records.set(record.version_ref, record);
      }
      for (const receipt of rows(data.receipts, isReceipt)) {
        counterResultFor(receipt);
        receipts.set(receipt.receipt_ref, receipt);
      }
    } else {
      for (const item of rows(data.items, isGoal))
        goals.set(item.goal_ref, item);
    }
    const next = data.next_cursor;
    if (
      next !== null &&
      (typeof next !== "string" || !next || cursors.has(next))
    )
      invalid();
    cursor = next;
    if (cursor) cursors.add(cursor);
  } while (
    cursor &&
    (cursors.size < count || (locate && !records.has(locate)))
  );
  return {
    goals: [...goals.values()],
    records,
    receipts: [...receipts.values()],
    title,
    more: cursor !== null,
    pages: cursors.size + Number(cursor === null),
  };
}

export function sameRecord(left: Version, right: Version) {
  return left.kind === right.kind && left.record_id === right.record_id;
}

export function referencesTo(records: Version[], target: Version) {
  return records.filter((record) =>
    record.links.some(
      (link) =>
        link.role === target.kind && link.version_ref === target.version_ref,
    ),
  );
}
