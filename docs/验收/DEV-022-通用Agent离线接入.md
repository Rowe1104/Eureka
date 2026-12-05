# DEV-022 通用 Agent 接入与隔离试验记录

基线为 `main@ed4e1a33d71c446693ad561936d6e5298f6781a0`，ARP 宿主来自已合入的 DEV-021（PR #19）。本轮验证普通试点任务的 FR-01/02/11、TC-01A/02/07/19/20 工程部分，涉及 ADR-005/013、INV-017～020/033、SEQ-04/05/13、F-13/14/22。项目方明确授权范围为隔离服务、合成身份与材料、零费用。

## 实际 Orca 会话

2026-12-06（Asia/Shanghai），同一个已派工的 Orca/Codex 会话分别使用参考 CLI 和直接 HTTPS 两条调用路径，在 WSL 回环地址读取实时 `/join.md`，按步骤选择可领任务、读取实际返回的公开材料并决定提交或交还。参考 CLI 版本 1，此次直接 HTTPS 客户端为 Python Requests 2.31.0；会话未取得可独立核实的模型供应商版本。每次新建测试项目及短票。两条路径均使用 PostgreSQL 16、SeaweedFS 版本对象、实签的 DARE 许可、两个分别校验来源的 TLS 监听器。

| 会话操作 | 合成材料与实际边界 | 服务回执（仅列 UUID 前缀） | 结果 |
| --- | --- | --- | --- |
| CLI 提交 | 普通工具 counter，输入一项公开 observation；向 store@1 提交 11 字节的整数计数。参考 CLI 先初始化票据，再单对象条件 PUT 并提交。 | 任务 `0bc32ea9`，提交 `101b9a58`，SUBMITTED；撤销成功，下一次 list 在本地停止。 | PASS |
| CLI 主动交还 | 领取同类合成任务，读一项材料、心跳，显式执行 stop、release、revoke。 | 任务 `e4e07735`，交还 `6d7b7a9b`，FAILED（user_stop）；再次 list 已停止。 | PASS |
| 直接 HTTPS 提交 | Requests 自行构造 ARP JSON 和租约头，读取一项公开输入，向另一个 TLS origin 条件 PUT 相同 11 字节，无 ARP Bearer。 | 任务 `fb2523be`，初始化 201、PUT 201、提交 202，回执 `3708fe65`，撤销 200。 | PASS |
| 直接 HTTPS 主动交还 | 无 CLI 调用，单独注册，读取列表、详情、上下文，心跳后交还并撤销，再用原 Agent 证查询。 | 任务 `fffa3b5f`，交还 `dc3663de`，FAILED（user_stop）；撤销 200，原证查询 403 REVOKED。 | PASS |

上述会话操作由当前 Agent 分步发起。服务端由测试操作者确认合成授权，私密短票经 0700 本地目录和 0600 文件交接。CLI 进程仅需 ARP 地址、对象地址、可信 CA 及该目录；直接客户端在内存构造认证头。服务端关闭访问日志，未调用模型 API。独立的 Chrome 158.0.8127.108 自动化使用合成本人身份核验同源界面，查看范围不产生 POST，选择限时两分钟得到短票 201，重新打开页面后以本人身份撤销得到 200。这项浏览器证据计入工程验收。

## 定向实库验证

| 场景 | 检查结果 |
| --- | --- |
| 两种独立客户端 × 提交／交还 | 四例通过。直接 HTTPX 按 OpenAPI 构造请求，参考客户端逐步重载磁盘状态。两者都经真实 TLS、PG 与对象存储。同一原始输入的 SHA-256 为 `b60bdcdcdb0692a0fea68a8ab35b192cdede3dd940c693be4eb53fbb9b027115`。 |
| 断线、幂等及限权 | 参考客户端在服务端已提交之后模拟丢回包，重启后以原键同体取回回执。实库断言仅一个关闭 Run、剩余 held 为零。直接客户端请求诊断日志或其他目的地得到 403。 |
| 到期、撤销、停止 | DEV-021 九项回归涵盖到期后心跳拒绝、撤销时先拒绝后回收、越权拒绝、注册／认领／提交／交还重放。新增本地用例检查非私密交接拒绝、对象目的地检查、PUT 后收到本地停止则不发提交。 |

定向命令在仓库的 Python 3.12 锁定验证环境执行。数据库与对象存储分别来自独立 Compose 项目的 postgres 和 objects 服务。

```sh
python -m pytest -q tests/unit/test_arp_client.py tests/integration/test_agent_onboarding.py
python -m pytest -q tests/integration/test_arp.py
ruff check src/eureka/arp_client.py src/eureka/arp_offline.py tests/unit/test_arp_client.py tests/integration/test_agent_onboarding.py tools/serve_arp_fixture.py
mypy src/eureka/arp_client.py src/eureka/arp_offline.py tests/unit/test_arp_client.py tests/integration/test_agent_onboarding.py
python tools/check_contracts.py
```

## 复验会话路径

在仓库根目录、隔离的 Docker 主机上运行以下命令。使用全新的 Compose 项目名和私有操作系统目录。`--no-deps` 将该场景限制为数据库和对象存储。服务启动后由另一终端操作，两个 TLS 端口仅映射主机回环地址。

```sh
dc() { docker compose --env-file .env.test.example -f compose.yaml -p eureka-dev022 "$@"; }
dc up -d --wait postgres objects
dc build verify
dc run --rm --name eureka-dev022-pilot --no-deps -p 127.0.0.1:18443:18443 -p 127.0.0.1:18444:18444 verify python -m tools.serve_arp_fixture /tmp/operator --container-loopback-ports
```

1. 等就绪提示。用 `docker cp eureka-dev022-pilot:/tmp/operator/ca.pem` 将本次公开证书复制到客户端的可信测试目录，用该证书读取 `https://127.0.0.1:18443/join.md`。
2. 本人界面使用主持方私有目录内的合成 `owner.json`，仅交给合成本人角色。另可由测试操作者在确认授权范围后执行 `docker exec eureka-dev022-pilot touch /tmp/operator/approve`，夹具调用正式 bootstrap 接口。只向客户端私密交接 `handoff.json`；用独立目录接收，确认 0600、归客户端用户所有。客户端运行 register。
3. 执行 `docker exec eureka-dev022-pilot touch /tmp/operator/decide` 触发真实选题许可。随后在客户端按指南列举任务、领取及交付。每次复测用新项目。核对回执后执行 `docker exec eureka-dev022-pilot touch /tmp/operator/close` 正常结束夹具、释放测试库。结束服务后移除本次临时凭据，停止隔离依赖服务。

## 剩余验收与回退

DEV-028 仍须在相应 C1 配置和授权后由至少两位独立参与者在兼容 ARP 1.0 的原会话分别完成 TC-01A/19/20，记录各自的同意、真实私密交接、历史会话及目录哨兵、客户端工具和出站边界、退出及独立见证。当前会话在具有通用 shell 权限的开发宿主上，仅验证公开材料路径和指定目的地；私人材料、真实订阅和工具级账号隔离未实测。真实模型调用、外部真人、公网发布及 C2 均未执行。两条路径仅验证同一 Orca/Codex 会话的工程行为。客户端产品覆盖数和真实参与者人数各自取自独立验收记录；本轮未验证两个客户端产品或两名独立参与者。

回退时停止专用 HTTPS 宿主、撤销仍在使用的授权并恢复原应用版本。此变更无迁移，保留既有数据库、对象版本和历史回执。候选的三阶段 Actions、最终提交及云审回执见 [PR #35](https://github.com/Rowe1104/Eureka/pull/35)。
