# 观察包与确认计划

**版本 1.0 · 开发评审稿。** 两类对象作为版本化配置通过现有工件与冻结快照接口登记。仅研究协议启用相应流程时使用；DARE 解释来源、权限、版本与预算，效应门槛和比较方法由 EVP 解释。引用都须解析到当前项目获准读取的不可变版本。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "Eureka 研究配置 1.0",
  "oneOf": [
    {
      "type": "object",
      "additionalProperties": false,
      "properties": {
        "kind": {
          "const": "observation_pack"
        },
        "version_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "source_refs": {
          "type": "array",
          "minItems": 1,
          "uniqueItems": true,
          "items": {
            "type": "string",
            "minLength": 1,
            "maxLength": 128
          }
        },
        "subject_identity_rule_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "probe_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "comparison_policy_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "window_policy_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "budget_policy_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        }
      },
      "required": [
        "kind",
        "version_ref",
        "source_refs",
        "subject_identity_rule_ref",
        "probe_ref",
        "comparison_policy_ref",
        "window_policy_ref",
        "budget_policy_ref"
      ]
    },
    {
      "type": "object",
      "additionalProperties": false,
      "properties": {
        "kind": {
          "const": "confirmation_plan"
        },
        "family_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "claim_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "exploration_ledger_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "exposure_ledger_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "comparator_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "effect_rule_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "unit_rule_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "sampling_plan_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "comparison_family_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "error_control_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "stopping_rule_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "analysis_code_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        },
        "analysis_mode": {
          "enum": [
            "fixed_sample",
            "sequential"
          ]
        },
        "holdout_allocation_rule_ref": {
          "type": "string",
          "minLength": 1,
          "maxLength": 128
        }
      },
      "required": [
        "kind",
        "family_ref",
        "claim_ref",
        "exploration_ledger_ref",
        "exposure_ledger_ref",
        "comparator_ref",
        "effect_rule_ref",
        "unit_rule_ref",
        "sampling_plan_ref",
        "comparison_family_ref",
        "error_control_ref",
        "stopping_rule_ref",
        "analysis_code_ref",
        "analysis_mode",
        "holdout_allocation_rule_ref"
      ]
    }
  ]
}
```

## 样例

```json
{
  "kind": "observation_pack",
  "version_ref": "version@1",
  "source_refs": [
    "authorized-catalog@1"
  ],
  "subject_identity_rule_ref": "subject_identity_rule@1",
  "probe_ref": "probe@1",
  "comparison_policy_ref": "comparison_policy@1",
  "window_policy_ref": "window_policy@1",
  "budget_policy_ref": "budget_policy@1"
}
```

```json
{
  "kind": "confirmation_plan",
  "family_ref": "family@1",
  "claim_ref": "claim@1",
  "exploration_ledger_ref": "exploration_ledger@1",
  "exposure_ledger_ref": "exposure_ledger@1",
  "comparator_ref": "comparator@1",
  "effect_rule_ref": "effect_rule@1",
  "unit_rule_ref": "unit_rule@1",
  "sampling_plan_ref": "sampling_plan@1",
  "comparison_family_ref": "comparison_family@1",
  "error_control_ref": "error_control@1",
  "stopping_rule_ref": "stopping_rule@1",
  "analysis_code_ref": "analysis_code@1",
  "analysis_mode": "fixed_sample",
  "holdout_allocation_rule_ref": "holdout_allocation_rule@1"
}
```

## 运行时不变量

- 冷启动前批准来源和探针，记录包摘要；探针变更后重新判定旧基线可比性。计划外提报沿提案接口进入，不要求先创建观察包。
- 探索/暴露账本引用是冻结时的不可变清单。后续曝光和分配以追加记录关联。确认样本在冻结后按预登记分配规则生成或启封，读取动作留痕，单位去重、族归属和暴露检查在宿主事务内执行。
- 固定样本达到预定条件才作正式判断；序贯模式须能解析预批准的序贯分析与停止规则。对未知的数据暴露历史作未确认处理。在指标、门槛或比较族变化后使用旧结果，须另记事后分析。
- Git 可为上述清单、生成器、评分器及分析代码提供源码版本；冻结和恢复依据同时保留内容摘要与受控归档。正式真值、被测者私有资料和运行凭证留在受控域。
