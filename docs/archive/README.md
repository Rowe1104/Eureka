# 历史文档与证据归档

当前需求、技术实现、验收和 Codex 交接统一位于 [docs/current](../current/README.md)。旧计划不再作为新开发的执行顺序。

## 1. 旧版入口快照

重整前四份入口文件按原字节保存在冻结归档中：
- [01 当前能力旧快照](legacy/2026-12-08/01-当前能力.md.frozen)
- [02 无人值守科研架构旧快照](legacy/2026-12-08/02-无人值守科研架构.md.frozen)
- [03 无人值守开发计划旧快照](legacy/2026-12-08/03-无人值守开发计划.md.frozen)
- [05 WP-00 规范旧快照](legacy/2026-12-08/05-WP-00-CI与研发预览基础设施规范.md.frozen)

使用 .md.frozen 后缀是为了保留原始字节，避免归档文件中的历史相对链接被误当作当前文档链接。原路径保留为兼容入口；与 docs/current 冲突时，以 docs/current 为当前产品和开发目标。已批准的安全、权限、预算、DARE、ARP/EVP 和机器契约不因重整而失效。

## 2. 其他历史材料

| 路径 | 内容 | 处理规则 |
|---|---|---|
| docs/wp00-acceptance.md、wp01-acceptance.md、wp02-acceptance.md、wp03-acceptance.md、wp04-acceptance.md | WP-00～04 工程/合成验收证据 | 保留原文，不作为当前任务清单 |
| docs/wp02-benchmark.md、wp03-studio-acceptance.md、wp00-ci-baseline.md | 历史基准、Studio 和 CI 细节 | 保留原文，复核历史结论 |
| docs/standards/ | ADR、FR/AR/TC、详细设计、DARE 不变量和契约 | 作为约束/技术参考；硬约束继续有效 |
| docs/standards/contracts/ | OpenAPI、Schema、事件、状态机、EVP/ARP 契约 | 机器契约权威入口，不得随意修改 |
| docs/research-protocols/ | 冻结科研协议、盲评与样本暴露规则 | 原始协议不可覆盖；正式研究按适用版本和授权执行 |
| docs/evidence/、docs/04-证据与历史索引.md | 原始验收索引和图片 | 保留，按 SHA/PR/Actions 追溯 |
| docs/development.md、docs/code-review.md | 运行操作和代码审查手册 | 继续使用；开工前核对命令与源码是否一致 |

## 3. 归档纪律

- 不删除历史 PR、commit、Actions、验收报告、冻结协议或原始样本摘要。
- 不把合成/局部验收改写为真实科研通过。
- 不因归档重复开发已验收能力。
- 旧文档中的状态快照、DEV/WP 进度和未完成清单可能过期，以当前源码、测试、合并记录和 docs/current/STATUS.md 为准。
- 新验收只追加记录，不覆盖既有历史。
