# Eureka

**面向 AGI 证据与潜在智能机制发现的自主科学探索系统。**

Eureka 用确定性科研控制内核 DARE、统一执行器及 ARP 接入协议、可替换 EVP 科学验证协议组织持续探索。项目不以训练大型模型为目标，不把能力评分当作 AGI 证明。研究假设、方法、实验、证据与反例可追溯、可复验、可演进。

**当前进入 DEV-028 首版运行集成阶段（核查基线 main@024a082b）。** DARE、合成科研闭环、ARP 通用接入、Essence 私有 Web、治理及安全恢复主要切片已经合入；默认 API 仍只有存活入口，私有业务宿主及科研持续运行尚需正常装配。真实独立参与者与 C2、L3/G0-D 尚待验收。下一阶段以 [26 运行集成设计](docs/开发基线/26-系统运行集成与持续科研设计.md) 和 [27 后续开发计划](docs/开发基线/27-后续开发任务与集成验收计划.md) 为依据；现有 DEV、核心契约、权限及发布边界不变。

## 本地开发

使用仓库指定的 Python `.python-version`、Node.js `.node-version` 和随该版本 Node.js 提供的 npm。Python 环境由 uv 0.13.13 管理。Windows 可在 PowerShell 中通过已有 Python 在本项目隔离安装 uv。

```powershell
py -m venv .local/bootstrap
.local/bootstrap/Scripts/python -m pip install uv==0.13.13
$env:Path = "$(Resolve-Path .local/bootstrap/Scripts);$env:Path"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $PWD '.local/python'
$env:UV_CACHE_DIR = Join-Path $PWD '.local/uv-cache'
```

Linux 和 macOS 可用同版本 uv，或者用 `python3 -m venv .local/bootstrap`，将上述可执行目录换成 `.local/bootstrap/bin`。

```text
uv sync --locked --managed-python
uv run --locked python -m uvicorn eureka.api:app --host 127.0.0.1 --port 8000
uv run --locked python -m eureka.worker
```

在不同终端启动 API 和 Worker。访问 `http://127.0.0.1:8000/healthz` 检查 API 进程。Worker 需要现有数据库与专用事件服务身份；完整本地开发栈、迁移及 Recovery 启动请按 [开发环境](docs/development.md)。当前 API 进程健康不等于业务就绪。按 Ctrl+C 停止服务。

```text
cd apps/web
npm ci
npm run dev
```

Web 在 `http://127.0.0.1:3000/` 显示 Essence 公共外观；私有 Studio 须连接已配置的项目宿主。公共科研数据尚未接入。用 `npm run build` 构建，随后运行 `npm test` 验证入口；现有隔离业务复验参见 [DEV-025 Essence](docs/验收/DEV-025-Essence工作台.md) 与 [DEV-022 ARP](docs/验收/DEV-022-通用Agent离线接入.md)。正常持久化运行入口由 DEV-028 M1 实现，不把测试夹具当作正式启动方式。

Python 检查从仓库根目录运行 `uv run --locked ruff format --check .`、`uv run --locked ruff check .`、`uv run --locked --group integration mypy` 和 `uv run --locked pytest`。Web 另有 `npm run format:check`、`npm run lint`、`npm run typecheck`。

完整开发环境、数据库迁移及隔离测试见 [S0 开发环境](docs/development.md)。

| 入口 | 内容 |
| --- | --- |
| [项目纲领与 ADR](docs/开发基线/00-项目纲领与架构决策.md) | 目标、原则、架构决策 |
| [开发基线索引](docs/开发基线/README.md) | PRD、架构、详细设计、接口、测试及部署 |
| [架构边界与扩展规范](docs/开发基线/11-核心架构边界与扩展规范.md) | 确定性内核、研究智能、方法扩展、执行器及依赖约束 |
| [开发准入与 Codex 交接](docs/开发基线/12-Codex开发准入与交接.md) | 契约缺口、里程碑、验收与工作切片 |
| [机器可读契约](docs/开发基线/contracts/README.md) | OpenAPI 与 JSON Schema |
| [AGENTS.md](AGENTS.md) | 代码 Agent 工作约定 |

研发先完成最小可恢复科研闭环，并行验证真实 Agent 的授权接入，按证据逐步扩展。

开发前置补充：[DARE 内核运行与事务规范](docs/开发基线/13-DARE内核运行与事务规范.md) · [开发冻结清单与项目决策](docs/开发基线/14-开发冻结清单与项目决策.md)。

静态契约验证：`python -m pip install -r tools/requirements-contracts.txt`，然后 `python tools/check_contracts.py`；以实际 CI 日志为准。

## 开发交接
负责人自行组织具体开发，Codex 按单项授权任务执行；ChatGPT 负责顶层设计和计划。首版通过 ARP 1.0 接入兼容 Agent、本地 Docker、后续自有模型 API、初期封闭研发。实际调用预算默认 0。

- [开发任务计划（DEV-000～031）](docs/开发基线/15-开发任务计划.md)
- [研发与 Agent 开发规范](docs/开发基线/16-研发与Agent开发规范.md)
- [AGENTS.md](AGENTS.md)

DEV-000 原始报告已复核；核对当前 SHA 正式 CI 和 22 的裁定后，负责人授权 DEV-001 即可确认 G0-A。环境建设归 S0，本机缺少 Python/Docker 不阻塞设计准入。不得将未运行检查或未验收能力标记为通过。

## 最终设计交接（2.0）
- [17 自主科研核心机制](docs/开发基线/17-自主科研核心机制与场景推演.md)
- [18 系统架构不变量](docs/开发基线/18-系统架构不变量规范.md)
- [19 核心交互时序](docs/开发基线/19-核心业务交互时序设计.md)
- [20 风险与 FMEA](docs/开发基线/20-系统风险分析与FMEA.md)
- [21 MVP 验收](docs/开发基线/21-MVP系统验收方案.md)
- [22 最终设计审查与开发交接](docs/开发基线/22-最终设计审查与开发交接.md)

D-07：首版正式契约统一为 1.0（OpenAPI 1.0.0），旧设计草案仅留 Git，不开发兼容层。真实科研版本仍可追溯。以当前基线的正式静态 CI 及 22 的准入裁定为准，不重复全量 DEV-000；核心约束严格，非核心实现按 16 灵活调整。

## 下一阶段开发

- [26 系统运行集成与持续科研设计](docs/开发基线/26-系统运行集成与持续科研设计.md)：正常启动、持久项目、四科研循环、私有 Web 与开放边界。
- [27 后续开发任务与集成验收计划](docs/开发基线/27-后续开发任务与集成验收计划.md)：M1～M6、任务依赖、真实验收及 Codex 下一步输入。
- [M6 首份科研协议](docs/科研协议/失败记录可见性-1.0.0.md)：失败记录可见性的等预算配对设计、冻结评分及三组合成复现。

优先 DEV-028/M1 与相关 M2/M3-min，真实参与者按 C1/C2 单独授权并在 DEV-028 核收。M5/M6 后续按正式 DEV 和实际授权开展。合并代码、CI 通过、运行验收与发布审批分别记录。
