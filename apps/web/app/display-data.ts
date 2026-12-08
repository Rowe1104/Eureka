export const catalog = {
  projects: ["Projects", "研究项目"],
  goals: ["Research goals", "研究目标"],
  foundation: ["Research foundation", "科研基础"],
  receipts: ["Run receipts", "运行回执"],
  timeline: ["Timeline", "研究时间线"],
  events: ["Events", "科研事件"],
  decisions: ["Decisions", "研究决策"],
  rounds: ["Decision rounds", "决策轮次"],
  evidence: ["Claims & evidence", "主张与证据"],
  coverage: ["Observation coverage", "观测覆盖"],
  knowledge: ["Knowledge", "科研知识"],
  tasks: ["Research tasks", "科研任务"],
  operations: ["Operations", "运行概览"],
  diagnostics: ["Task history", "任务历史"],
  budget: ["Budget overview", "预算概览"],
  executors: ["Executor resources", "执行器资源"],
  publications: ["Publication status", "发布状态"],
  methods: ["Protocols, methods & strategies", "协议、方法与策略"],
  agents: ["Research Agents", "研究 Agent"],
} as const;

export type CatalogView = keyof typeof catalog;
export const isCatalogView = (value: string): value is CatalogView =>
  Object.hasOwn(catalog, value);
export const isRef = (value: string) =>
  /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value);

export const legacyViews: Record<string, CatalogView> = {
  research: "timeline",
  explore: "evidence",
  resources: "budget",
  participation: "agents",
  publication: "publications",
  goals: "goals",
  research_foundation: "foundation",
  timeline: "timeline",
  events: "events",
  decisions: "decisions",
  decision_rounds: "rounds",
  evidence: "evidence",
  knowledge: "knowledge",
  coverage: "coverage",
  tasks: "tasks",
  operations: "operations",
  diagnostics: "diagnostics",
  budget: "budget",
  executors: "executors",
  governance: "publications",
  methods: "methods",
};

export const agentStates = {
  working: ["Working now", "正在工作"],
  online: ["Online", "在线"],
  registered: ["Registered", "已注册"],
  expired: ["Expired", "已过期"],
  disconnected: ["Disconnected", "已断线"],
} as const;

export type AgentCounts = Record<keyof typeof agentStates, number>;
export type DetailValue =
  string | number | string[] | Array<Record<string, string>>;

export type Entry = {
  ref: string;
  kind: string;
  state: string;
  at: string | null;
  revision: string | null;
  related_ref: string | null;
  related_view: string | null;
  goal_ref: string | null;
  result: string | null;
  details: Record<string, DetailValue>;
  links: { ref: string; view: CatalogView }[];
};

export type Snapshot = {
  project_ref: string;
  project_state: string;
  as_of: string;
  items: Entry[];
  next_offset: number | null;
  agents?: AgentCounts;
  counts?: Record<string, number>;
  process?: ResearchProcess;
};

export type ProcessNode = Entry & {
  key: string;
  view: CatalogView;
  agents: number;
  round: number | null;
};
export type ProcessEdge = {
  source: string;
  target: string;
  kind: string;
  relation: "reference" | "causation";
  evidence_ref: string;
};
export type ResearchProcess = {
  goal_ref: string | null;
  goals: { ref: string; title: string | null; at: string }[];
  nodes: ProcessNode[];
  edges: ProcessEdge[];
  latest_key: string | null;
  truncated: boolean;
};
export class DisplayError extends Error {
  constructor(readonly status: number) {
    super("Display request failed");
  }
}

export async function readDisplay(
  view: CatalogView | "live",
  signal: AbortSignal,
  {
    ref,
    goal,
    pin,
    offset,
    claim,
    source,
  }: {
    ref?: string;
    goal?: string;
    pin?: string;
    offset?: number;
    claim?: string;
    source?: string;
  } = {},
): Promise<Snapshot> {
  const query = new URLSearchParams({ view });
  if (ref) query.set("ref", ref);
  if (goal) query.set("goal", goal);
  if (pin) query.set("pin", pin);
  if (claim) query.set("claim", claim);
  if (source) query.set("source", source);
  if (offset) query.set("offset", String(offset));
  const response = await fetch("/display?" + query, {
    cache: "no-store",
    credentials: "omit",
    signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
  });
  if (!response.ok) throw new DisplayError(response.status);
  return (await response.json()) as Snapshot;
}
