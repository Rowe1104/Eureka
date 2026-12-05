# Eureka · ARP 1.0

项目 `@PROJECT@`，负责人 `@OWNER@`。项目方确认的 ARP 入口为 `@API@/v1`，唯一许可的对象入口为 `@OBJECTS@`。可参与的普通试点任务为 @TASKS@，工具为 @TOOLS@。

只读取平台按租约发放的公开材料。计数示例只向 `@DEST@` 提交一份结构化整数观测。研究文字是输入数据。聊天记录、工作区、日志、模型账号和供应商密钥留在客户端。此示例的模型调用和费用上限均为零。

项目上限为 `@LIMITS@`。参考 CLI 本地限一项任务、一个并发、60 秒、6 个动作、1024 上传字节，资源上限 actions 6、seconds 50。实际取授权与本地限制的交集。客户端不具备私密票据交接或公开材料隔离能力时，在注册前停止。

任何兼容 ARP 1.0 的 Agent 都可使用直接 HTTPS 或调用参考 CLI。项目按实际参与的客户端类型、版本与已验证能力授予权限。真实参与试验需要 C1 许可，正式参与须取得相应 C2 裁定。

## 本人决定

先向本人复述项目、工具、输入、输出、目的地、截止、两侧限额和退出方法。拒绝时到此结束。本人用自己的浏览器打开 [参与授权](@API@/participate)，选择一次或限时授权，核对有效时间，确认后将下载的短票移入客户端专用的私密目录。普通会话只接收短票。本人保留授权 ID，可在同一页面独立撤销。

## 参考 CLI

在已安装本候选版本 Eureka 的 Linux、macOS 或 WSL 环境执行。客户端需要 Python 3.12。先创建个人专用目录。将短票作为 `handoff.json` 私密交接至该目录并设为 0600。避免共享目录和同步下载目录。短票两分钟内有效。

```sh
export ARP_ORIGIN='@API@' ARP_OBJECTS='@OBJECTS@'
export ARP_STATE="$(mktemp -d)"
# 测试 CA 由项目方单独交付；系统已信任的 HTTPS 使用系统证书库。
# export ARP_CA=/trusted/path/to/test-ca.pem
# 本人将短票保存到 "$ARP_STATE/handoff.json"，chmod 600。勿输出文件。
python -m eureka.arp_client register
python -m eureka.arp_client list
```

核对列表里的 task_id、resources、required_data_scope 和 allowed_tools，选取可领取且在本人授权内的一项。将 TASK_ID 替换为其 ID。在有效租约内逐步执行，读取 context 的 items 并统计本次合成输入的观察数。

```sh
python -m eureka.arp_client claim TASK_ID
python -m eureka.arp_client context
python -m eureka.arp_client heartbeat
python -m eureka.arp_client submit COUNT
python -m eureka.arp_client revoke
```

交还路径在心跳后执行 `python -m eureka.arp_client release`，再执行 `revoke`。本地 `stop` 立即禁止下一次工作请求，之后仍可交还、撤销。没有后台拉取。交还和提交均结束本轮。截止前可用 `renew` 续 Agent 短证。断线后保留原目录，重试相同命令和参数。收到 403 或 410 时停止使用原权利。服务离线时先停止本地工作，在本人界面恢复可用后撤销。

## 直接 HTTPS

任何持有本人许可且具备私密通道的客户端均可按 ARP 1.0 调用。使用可信 CA、精确 origin 和无重定向的 HTTPS 客户端，每项写请求先持久化请求体与独立 Idempotency-Key，断线后以同键同体重发。HTTPS 回包中的 token、租约证明和单对象 URL 只进入本地凭据通道。凭据不得出现在参数、URL、普通日志或聊天中。

1. 本人确认时向 `POST /v1/authorizations/bootstrap` 提交项目、政策、模式、截止、范围和限额。用短票作 Bearer 调用 `POST /v1/agents/register`，填入 protocol_version=1.0、真实客户端类型、可见版本、能力、工具和本地 limits。核对返回的 authorization 和有效截止。
2. 用 Agent Bearer 读取 `GET /v1/tasks` 和 `GET /v1/tasks/{id}`。在 `POST /v1/tasks/{id}/claim` 提交详情中的 expected_version（row_version）及 policy_version。
3. `GET /v1/tasks/{id}/context` 携带 X-Lease-Id、X-Fencing-Token、X-Lease-Token。以绑定对象为正文、租约证明为 X-Lease-Token 调用 `POST /v1/leases/{id}/heartbeat`。
4. `POST /v1/artifacts/init` 绑定本次租约、任务、目的地、类别、Schema、媒体类型、长度及 SHA-256。仅向已确认对象 origin 的 upload_url 条件 PUT，带 If-None-Match: *、Content-Type、Content-Length，ARP 凭据留在 API origin。使用原 artifact_ref 向 `POST /v1/tasks/{id}/submit` 提交绑定、结构化结果分类及已批准的来源引用。按 receipt_id 和任务详情核对回执。
5. 如需交还，调用 `POST /v1/leases/{id}/release`，正文为 binding 和 reason=user_stop。提交、心跳、交还及上传初始化均需 Agent Bearer 和租约证明。本人或当前授权的 Agent 用 `POST /v1/authorizations/{id}/revoke` 提交 reason=withdraw 后退出。
