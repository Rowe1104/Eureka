import { type Row } from "./data";
export class WorkspaceError extends Error {
  constructor(
    readonly code: string,
    readonly correlation: string = "",
  ) {
    super(code);
  }
}
const descriptions: Record<string, [string, string]> = {
  WORKSPACE_OFFLINE: [
    "The private project host is not connected.",
    "私有项目宿主尚未连接。",
  ],
  UNAVAILABLE: [
    "The service is unavailable. Try again.",
    "服务暂时不可用，请重试。",
  ],
  INVALID_CREDENTIAL: [
    "The credential has expired or is invalid for this operation.",
    "凭据已过期或当前身份不能使用该入口。",
  ],
  SCOPE_DENIED: [
    "This identity does not have permission.",
    "当前身份没有此项权限。",
  ],
  REVOKED: ["Access has expired or was revoked.", "授权已撤销或过期。"],
  PROJECT_PAUSED: ["The project is paused.", "项目已暂停。"],
  NOT_FOUND: ["No accessible record was found.", "记录不可见或不存在。"],
  VERSION_CONFLICT: [
    "The version or snapshot changed. Check the latest record.",
    "版本或快照已变更，请重新核对。",
  ],
  INDEPENDENCE_UNMET: [
    "The independence requirement was not met.",
    "独立性条件未满足。",
  ],
  BAD_REQUEST: [
    "Check the reference or start a fresh query.",
    "请核对引用或重新查询。",
  ],
  INVALID_RESPONSE: ["The response is incomplete.", "服务返回的数据不完整。"],
  NETWORK: ["The connection was interrupted.", "连接中断。"],
  IDEMPOTENCY_MISMATCH: [
    "This command ID is already bound to different input.",
    "此命令 ID 已绑定其他输入。",
  ],
};
export function failure(e: unknown) {
  return e instanceof WorkspaceError ? e : new WorkspaceError("NETWORK");
}
export function message(
  e: WorkspaceError,
  t: (en: string, zh: string) => string,
) {
  const [en, zh] = descriptions[e.code] ?? [
    "Request declined.",
    "请求被拒绝。",
  ];
  return [t(en, zh), e.code, e.correlation].filter(Boolean).join(" · ");
}
export type RequestView = (
  view: string,
  input?: Row,
  signal?: AbortSignal,
) => Promise<Row>;
