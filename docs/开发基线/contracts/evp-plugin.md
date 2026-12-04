# EVP 插件调用与清单 Schema

| 编号 | 状态 | 版本 |
| --- | --- | --- |
| EVP-S01 | 开发评审稿 · 设计提议 | 1.0 |

同一根 Schema 描述 manifest、call、success 和 failure。宿主先校验信封与方法专用输入输出，再按清单登记的不可变 Schema 检查引用内容。examples 为结构样本，示例签名与摘要只用于形状验证。 调用语义见[系统接口设计](../04-系统接口设计.md)。完整 JSON Schema 见以下独立文件。

**机器可读权威文件：** [evp-plugin.schema.json](evp-plugin.schema.json)。

启用自主观察或科学确认时，通过快照或调用的输入引用加载[研究配置契约](research-profiles.md)。宿主检查来源权限、被选研究族及数据暴露记录，并将结构化判断与探索候选区分存储；原插件调用信封版本保持 1.0。
