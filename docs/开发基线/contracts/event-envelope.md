# DARE 领域事件信封 Schema

| 编号 | 状态 | 版本 |
| --- | --- | --- |
| ARP-E01 | 开发评审稿 · 设计提议 | 1.0 |

内核与订阅者以 event_id 去重。payload_ref 只指向该项目内不可变的已登记事件载荷，载荷读取另行鉴权。此信封不作为公网事件订阅授权。 调用语义见[系统接口设计](../04-系统接口设计.md)。以下为完整 JSON Schema。

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "DARE 事件信封 1.0 · 开发评审稿",
  "type": "object",
  "properties": {
    "schema_version": {"const":"1.0"},
    "event_type": {
      "enum": [
        "Goal.Created",
        "Hypothesis.Proposed",
        "Plan.Submitted",
        "Task.Created",
        "Task.Completed",
        "Task.Failed",
        "Lease.Expired",
        "Artifact.Submitted",
        "Artifact.Validated",
        "Conflict.Detected",
        "Knowledge.Updated",
        "Research.Stalled",
        "Budget.Exhausted",
        "Policy.Updated",
        "Task.Claimed",
        "Lease.Released",
        "Session.Stepped",
        "Session.Closed",
        "Session.Interrupted",
        "Snapshot.Frozen",
        "Analysis.Recorded",
        "Judgment.Appended",
        "Proposal.Decided",
        "Publication.Reviewed",
        "Evidence.Published",
        "Project.Paused",
        "Project.Resumed",
        "Authorization.Revoked"
      ]
    },
    "event_id": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "project_id": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "aggregate_id": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "aggregate_type": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "aggregate_version": {"type":"integer","minimum":1},
    "correlation_id": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "causation_id": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "occurred_at": {"type":"string","format":"date-time"},
    "actor_ref": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "policy_version": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "payload_ref": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
    "payload_sha256": {"type":"string","pattern":"^[a-f0-9]{64}$"},
    "source_refs": {
      "type": "array",
      "items": {"type":"string","pattern":"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$"},
      "minItems": 0,
      "maxItems": 512
    },
    "visibility": {"enum":["project","controlled","governance"]}
  },
  "additionalProperties": false,
  "required": [
    "schema_version",
    "event_type",
    "event_id",
    "project_id",
    "aggregate_id",
    "aggregate_type",
    "aggregate_version",
    "correlation_id",
    "occurred_at",
    "actor_ref",
    "policy_version",
    "payload_ref",
    "payload_sha256",
    "source_refs",
    "visibility"
  ],
  "examples": [
    {
      "schema_version": "1.0",
      "event_type": "Artifact.Submitted",
      "event_id": "E-2",
      "project_id": "P-demo",
      "aggregate_id": "O-1",
      "aggregate_type": "artifact",
      "aggregate_version": 1,
      "correlation_id": "trace-1",
      "causation_id": "Q-1",
      "occurred_at": "2026-12-04T08:00:00Z",
      "actor_ref": "A-1",
      "policy_version": "policy-1",
      "payload_ref": "payload-2",
      "payload_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "source_refs": ["R-1"],
      "visibility": "project"
    }
  ]
}
```
