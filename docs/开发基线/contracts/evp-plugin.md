# EVP 插件调用与清单 Schema

| 编号 | 状态 | 版本 |
| --- | --- | --- |
| EVP-S01 | 开发评审稿 · 设计提议 | 1.0 |

同一根 Schema 描述 manifest、call、success 和 failure。宿主先校验信封与方法专用输入输出，再按清单登记的不可变 Schema 检查引用内容。examples 为结构样本，示例签名与摘要只用于形状验证。 调用语义见[系统接口设计](../04-系统接口设计.md)。以下为完整 JSON Schema。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "EVP 插件边界 1.0 · 开发评审稿",
  "oneOf": [
    {"$ref":"#/$defs/manifest"},
    {"$ref":"#/$defs/call"},
    {"$ref":"#/$defs/success"},
    {"$ref":"#/$defs/failure"}
  ],
  "$defs": {
    "id": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "digest": {"type":"string","pattern":"^[a-f0-9]{64}$"},
    "entry": {
      "type": "object",
      "properties": {
        "method": {
          "enum": [
            "propose",
            "execute",
            "generate_world",
            "reset",
            "observe",
            "step",
            "evaluate",
            "analyze",
            "assess",
            "rank",
            "extract"
          ]
        },
        "input_schema_ref": {"$ref":"#/$defs/id"},
        "output_schema_ref": {"$ref":"#/$defs/id"},
        "domain": {
          "enum": [
            "research",
            "executor",
            "generator",
            "subject_adapter",
            "scorer",
            "analyzer",
            "evidence",
            "scheduler",
            "knowledge"
          ]
        }
      },
      "additionalProperties": false,
      "required": ["method","input_schema_ref","output_schema_ref","domain"]
    },
    "limits": {
      "type": "object",
      "properties": {
        "wall_ms": {"type":"integer","minimum":1},
        "memory_bytes": {"type":"integer","minimum":1},
        "max_output_bytes": {"type":"integer","minimum":1},
        "network": {"enum":["none","allowlist"]},
        "network_policy_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["wall_ms","memory_bytes","max_output_bytes","network"],
      "if": {"properties":{"network":{"const":"allowlist"}}},
      "then": {"required":["network_policy_ref"]}
    },
    "manifest": {
      "type": "object",
      "properties": {
        "kind": {"const":"manifest"},
        "schema_version": {"const":"1.0"},
        "plugin_id": {"$ref":"#/$defs/id"},
        "plugin_version": {"$ref":"#/$defs/id"},
        "api_version": {"const":"1.0"},
        "entrypoints": {"type":"array","items":{"$ref":"#/$defs/entry"},"minItems":1,"maxItems":512},
        "subscriptions": {"type":"array","items":{"$ref":"#/$defs/id"},"minItems":0,"maxItems":512},
        "permissions": {
          "type": "array",
          "items": {
            "enum": [
              "context.read",
              "proposal.emit",
              "artifact.stage",
              "world.generate",
              "world.reset",
              "world.observe",
              "world.step",
              "truth.read",
              "observation.read",
              "analysis.stage",
              "judgment.propose",
              "schedule.rank",
              "knowledge.propose"
            ]
          },
          "minItems": 0,
          "maxItems": 512
        },
        "limits": {"$ref":"#/$defs/limits"},
        "image_sha256": {"$ref":"#/$defs/digest"},
        "signature": {
          "type": "object",
          "properties": {
            "algorithm": {"const":"Ed25519"},
            "key_id": {"$ref":"#/$defs/id"},
            "value": {"type":"string","pattern":"^[A-Za-z0-9_-]{86}$"}
          },
          "additionalProperties": false,
          "required": ["algorithm","key_id","value"]
        }
      },
      "additionalProperties": false,
      "required": [
        "kind",
        "schema_version",
        "plugin_id",
        "plugin_version",
        "api_version",
        "entrypoints",
        "subscriptions",
        "permissions",
        "limits",
        "image_sha256",
        "signature"
      ]
    },
    "call": {
      "type": "object",
      "properties": {
        "kind": {"const":"call"},
        "schema_version": {"const":"1.0"},
        "request_id": {"$ref":"#/$defs/id"},
        "project_ref": {"$ref":"#/$defs/id"},
        "plugin_id": {"$ref":"#/$defs/id"},
        "plugin_version": {"$ref":"#/$defs/id"},
        "method": {
          "enum": [
            "propose",
            "execute",
            "generate_world",
            "reset",
            "observe",
            "step",
            "evaluate",
            "analyze",
            "assess",
            "rank",
            "extract"
          ]
        },
        "capability_ref": {"$ref":"#/$defs/id"},
        "snapshot_ref": {"$ref":"#/$defs/id"},
        "deadline": {"type":"string","format":"date-time"},
        "input": {}
      },
      "additionalProperties": false,
      "required": [
        "kind",
        "schema_version",
        "request_id",
        "project_ref",
        "plugin_id",
        "plugin_version",
        "method",
        "capability_ref",
        "deadline",
        "input"
      ],
      "allOf": [
        {
          "if": {"properties":{"method":{"const":"propose"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/propose_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"execute"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/execute_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"generate_world"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/generate_world_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"reset"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/reset_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"observe"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/observe_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"step"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/step_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"evaluate"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/evaluate_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"analyze"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/analyze_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"assess"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/assess_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"rank"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/rank_in"}}}
        },
        {
          "if": {"properties":{"method":{"const":"extract"}}},
          "then": {"properties":{"input":{"$ref":"#/$defs/extract_in"}}}
        }
      ]
    },
    "success": {
      "type": "object",
      "properties": {
        "kind": {"const":"success"},
        "schema_version": {"const":"1.0"},
        "request_id": {"$ref":"#/$defs/id"},
        "project_ref": {"$ref":"#/$defs/id"},
        "plugin_id": {"$ref":"#/$defs/id"},
        "plugin_version": {"$ref":"#/$defs/id"},
        "method": {
          "enum": [
            "propose",
            "execute",
            "generate_world",
            "reset",
            "observe",
            "step",
            "evaluate",
            "analyze",
            "assess",
            "rank",
            "extract"
          ]
        },
        "output": {}
      },
      "additionalProperties": false,
      "required": ["kind","schema_version","request_id","project_ref","plugin_id","plugin_version","method","output"],
      "allOf": [
        {
          "if": {"properties":{"method":{"const":"propose"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/propose_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"execute"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/execute_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"generate_world"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/generate_world_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"reset"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/reset_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"observe"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/observe_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"step"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/step_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"evaluate"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/evaluate_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"analyze"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/analyze_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"assess"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/assess_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"rank"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/rank_out"}}}
        },
        {
          "if": {"properties":{"method":{"const":"extract"}}},
          "then": {"properties":{"output":{"$ref":"#/$defs/extract_out"}}}
        }
      ]
    },
    "failure": {
      "type": "object",
      "properties": {
        "kind": {"const":"failure"},
        "schema_version": {"const":"1.0"},
        "request_id": {"$ref":"#/$defs/id"},
        "project_ref": {"$ref":"#/$defs/id"},
        "plugin_id": {"$ref":"#/$defs/id"},
        "plugin_version": {"$ref":"#/$defs/id"},
        "method": {
          "enum": [
            "propose",
            "execute",
            "generate_world",
            "reset",
            "observe",
            "step",
            "evaluate",
            "analyze",
            "assess",
            "rank",
            "extract"
          ]
        },
        "code": {
          "enum": [
            "UNSUPPORTED_VERSION",
            "DENIED",
            "SCHEMA_INVALID",
            "DEADLINE",
            "RESOURCE_EXHAUSTED",
            "EXECUTION_UNCERTAIN",
            "TEMPORARY",
            "REVOKED"
          ]
        },
        "retryable": {"type":"boolean"},
        "diagnostic_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": [
        "kind",
        "schema_version",
        "request_id",
        "project_ref",
        "plugin_id",
        "plugin_version",
        "method",
        "code",
        "retryable",
        "diagnostic_ref"
      ]
    },
    "propose_in": {
      "type": "object",
      "properties": {"context_ref":{"$ref":"#/$defs/id"},"snapshot_ref":{"$ref":"#/$defs/id"}},
      "additionalProperties": false,
      "required": ["context_ref"]
    },
    "propose_out": {
      "type": "object",
      "properties": {"proposal_ref":{"$ref":"#/$defs/id"}},
      "additionalProperties": false,
      "required": ["proposal_ref"]
    },
    "execute_in": {
      "type": "object",
      "properties": {
        "task_ref": {"$ref":"#/$defs/id"},
        "context_ref": {"$ref":"#/$defs/id"},
        "output_schema_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["task_ref","context_ref","output_schema_ref"]
    },
    "execute_out": {
      "type": "object",
      "properties": {
        "result_ref": {"$ref":"#/$defs/id"},
        "outcome": {"enum":["observed","negative","inconclusive","execution_failed","incomplete"]}
      },
      "additionalProperties": false,
      "required": ["result_ref","outcome"]
    },
    "generate_world_in": {
      "type": "object",
      "properties": {
        "snapshot_ref": {"$ref":"#/$defs/id"},
        "private_seed_ref": {"$ref":"#/$defs/id"},
        "restricted_config_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["snapshot_ref","private_seed_ref","restricted_config_ref"]
    },
    "generate_world_out": {
      "type": "object",
      "properties": {"world_ref":{"$ref":"#/$defs/id"},"private_truth_ref":{"$ref":"#/$defs/id"}},
      "additionalProperties": false,
      "required": ["world_ref","private_truth_ref"]
    },
    "reset_in": {
      "type": "object",
      "properties": {
        "world_ref": {"$ref":"#/$defs/id"},
        "session_ref": {"$ref":"#/$defs/id"},
        "checkpoint_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["world_ref","session_ref"]
    },
    "reset_out": {
      "type": "object",
      "properties": {"initial_state_ref":{"$ref":"#/$defs/id"},"observation_ref":{"$ref":"#/$defs/id"}},
      "additionalProperties": false,
      "required": ["initial_state_ref","observation_ref"]
    },
    "observe_in": {
      "type": "object",
      "properties": {
        "session_ref": {"$ref":"#/$defs/id"},
        "state_ref": {"$ref":"#/$defs/id"},
        "observation_schema_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["session_ref","state_ref","observation_schema_ref"]
    },
    "observe_out": {
      "type": "object",
      "properties": {"observation_ref":{"$ref":"#/$defs/id"}},
      "additionalProperties": false,
      "required": ["observation_ref"]
    },
    "step_in": {
      "type": "object",
      "properties": {
        "session_ref": {"$ref":"#/$defs/id"},
        "state_ref": {"$ref":"#/$defs/id"},
        "action_ref": {"$ref":"#/$defs/id"},
        "stable_action_id": {"$ref":"#/$defs/id"},
        "action_seq": {"type":"integer","minimum":1}
      },
      "additionalProperties": false,
      "required": ["session_ref","state_ref","action_ref","stable_action_id","action_seq"]
    },
    "step_out": {
      "type": "object",
      "properties": {
        "next_state_ref": {"$ref":"#/$defs/id"},
        "observation_ref": {"$ref":"#/$defs/id"},
        "done": {"type":"boolean"},
        "meter_units": {"type":"integer","minimum":0}
      },
      "additionalProperties": false,
      "required": ["next_state_ref","observation_ref","done","meter_units"]
    },
    "evaluate_in": {
      "type": "object",
      "properties": {
        "run_ref": {"$ref":"#/$defs/id"},
        "private_truth_ref": {"$ref":"#/$defs/id"},
        "scoring_config_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["run_ref","private_truth_ref","scoring_config_ref"]
    },
    "evaluate_out": {
      "type": "object",
      "properties": {"score_ref":{"$ref":"#/$defs/id"},"check_ref":{"$ref":"#/$defs/id"}},
      "additionalProperties": false,
      "required": ["score_ref","check_ref"]
    },
    "analyze_in": {
      "type": "object",
      "properties": {
        "snapshot_ref": {"$ref":"#/$defs/id"},
        "analysis_code_ref": {"$ref":"#/$defs/id"},
        "population_manifest_ref": {"$ref":"#/$defs/id"},
        "observation_refs": {"type":"array","items":{"$ref":"#/$defs/id"},"minItems":0,"maxItems":512},
        "termination_refs": {"type":"array","items":{"$ref":"#/$defs/id"},"minItems":0,"maxItems":512}
      },
      "additionalProperties": false,
      "required": ["snapshot_ref","analysis_code_ref","population_manifest_ref","observation_refs","termination_refs"]
    },
    "analyze_out": {
      "type": "object",
      "properties": {
        "analysis_ref": {"$ref":"#/$defs/id"},
        "unit_definition_ref": {"$ref":"#/$defs/id"},
        "exclusion_manifest_ref": {"$ref":"#/$defs/id"},
        "eligible_units": {"type":"integer","minimum":0},
        "included_units": {"type":"integer","minimum":0}
      },
      "additionalProperties": false,
      "required": ["analysis_ref","unit_definition_ref","exclusion_manifest_ref","eligible_units","included_units"]
    },
    "assess_in": {
      "type": "object",
      "properties": {
        "analysis_ref": {"$ref":"#/$defs/id"},
        "claim_ref": {"$ref":"#/$defs/id"},
        "criteria_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["analysis_ref","claim_ref","criteria_ref"]
    },
    "assess_out": {
      "type": "object",
      "properties": {
        "judgment_proposal_ref": {"$ref":"#/$defs/id"},
        "assessment": {"enum":["supports","challenges","inconclusive"]},
        "scope": {"type":"string","minLength":1,"maxLength":4096},
        "reason": {"type":"string","minLength":1,"maxLength":4096}
      },
      "additionalProperties": false,
      "required": ["judgment_proposal_ref","assessment","scope","reason"]
    },
    "rank_in": {
      "type": "object",
      "properties": {
        "eligible_tasks": {"type":"array","items":{"$ref":"#/$defs/id"},"minItems":0,"maxItems":512},
        "budget_snapshot": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["eligible_tasks","budget_snapshot"]
    },
    "rank_out": {
      "type": "object",
      "properties": {
        "ranking": {
          "type": "array",
          "items": {
            "type": "object",
            "properties": {"task_ref":{"$ref":"#/$defs/id"},"reason":{"type":"string","minLength":1,"maxLength":4096}},
            "additionalProperties": false,
            "required": ["task_ref","reason"]
          },
          "minItems": 0,
          "maxItems": 512
        }
      },
      "additionalProperties": false,
      "required": ["ranking"]
    },
    "extract_in": {
      "type": "object",
      "properties": {
        "authorized_refs": {"type":"array","items":{"$ref":"#/$defs/id"},"minItems":1,"maxItems":512},
        "schema_ref": {"$ref":"#/$defs/id"}
      },
      "additionalProperties": false,
      "required": ["authorized_refs","schema_ref"]
    },
    "extract_out": {
      "type": "object",
      "properties": {"knowledge_proposal_refs":{"type":"array","items":{"$ref":"#/$defs/id"},"minItems":0,"maxItems":512}},
      "additionalProperties": false,
      "required": ["knowledge_proposal_refs"]
    }
  },
  "examples": [
    {
      "kind": "manifest",
      "schema_version": "1.0",
      "plugin_id": "evp-demo",
      "plugin_version": "1.0.0",
      "api_version": "1.0",
      "entrypoints": [
        {
          "method": "evaluate",
          "input_schema_ref": "evp.eval.input@1",
          "output_schema_ref": "evp.eval.output@1",
          "domain": "scorer"
        }
      ],
      "subscriptions": ["Artifact.Submitted"],
      "permissions": ["truth.read","observation.read","artifact.stage"],
      "limits": {"wall_ms":1000,"memory_bytes":4194304,"max_output_bytes":1024,"network":"none"},
      "image_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "signature": {
        "algorithm": "Ed25519",
        "key_id": "example-key",
        "value": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
      }
    },
    {
      "kind": "call",
      "schema_version": "1.0",
      "request_id": "req-1",
      "project_ref": "P-demo",
      "plugin_id": "evp-demo",
      "plugin_version": "1.0.0",
      "method": "evaluate",
      "capability_ref": "cap-eval-1",
      "snapshot_ref": "F-1",
      "deadline": "2026-12-04T08:05:00Z",
      "input": {"run_ref":"R-1","private_truth_ref":"truth-1","scoring_config_ref":"scorer@1"}
    },
    {
      "kind": "success",
      "schema_version": "1.0",
      "request_id": "req-1",
      "project_ref": "P-demo",
      "plugin_id": "evp-demo",
      "plugin_version": "1.0.0",
      "method": "evaluate",
      "output": {"score_ref":"score-1","check_ref":"check-1"}
    },
    {
      "kind": "failure",
      "schema_version": "1.0",
      "request_id": "req-1",
      "project_ref": "P-demo",
      "plugin_id": "evp-demo",
      "plugin_version": "1.0.0",
      "method": "evaluate",
      "code": "DEADLINE",
      "retryable": false,
      "diagnostic_ref": "diag-1"
    }
  ]
}
```

启用自主观察或科学确认时，通过快照或调用的输入引用加载[研究配置契约](research-profiles.md)。宿主检查来源权限、被选研究族及数据暴露记录，并将结构化判断与探索候选区分存储；原插件调用信封版本保持 1.0。
