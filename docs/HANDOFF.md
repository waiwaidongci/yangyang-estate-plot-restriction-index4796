# 离线批次交接（Offline Batch Handoff）

现场班组在设备上按当时加载的图则版次核查路线，回场同步时服务可能已经切到
新版图则。`handoff` 领域把一次离线上传固化为一个**批次**，在同一事务内完成
去重、原样留存设备结论、按当前版次复算，并一次形成两份可回读清单：

- `release_list`（放行清单）：原结论在当前证据下仍然成立的路线；
- `recheck_list`（待复检清单）：被新封闭压住、只剩来源告警、证据被暂扣或
  拓扑/版次漂移的路线，交接不能算完成。

完整六路线故事已固化为可回放场景：

```sh
python3 -m service --db state/offline-handoff.sqlite3 demo \
  --scenario fixtures/offline-handoff.json
```

场景共 28 步，覆盖 v1→v5 切版、六条路线、重复上传、同批重试、清单回读、
告警解除、复检完成与终态粘性。批次载荷样例见
[`examples/offline-batch-crew-a.json`](../examples/offline-batch-crew-a.json)。

## 业务不变量

1. **原版次与原结论不丢失。** 每条目永久保存设备上报的 `version`（场景中为
   4）与 `outcome`（设备保存的结论，如 `field_route_clear`），可选保存设备
   完整结果 `result` 与 `signature`。服务复算结果写入独立的
   `current_version`/`current_outcome`/`current`，任何后续重读或重试都不会
   覆盖设备记录。
2. **受新封闭影响的检查不算交接完成。** 当前复算为
   `route_intersects_work_bounds` 且阻挡记录是设备版次之后新增/变更的封闭
   图则时，条目标记 `reason=new_closure` 并进入待复检清单；批次状态保持
   `awaiting_recheck`，直到所有待复检条目完成复检。
3. **同一批重试不重复。** 批次以 `batch` 为业务主键：相同批次号且输入摘要
   一致时，直接回读已存清单（响应 `created=false`），不新增批次、条目或
   重复记录；同批次号绑定不同内容返回 409 `batch_reused`。批次内重复上传的
   同一路线（相同查询指纹，无论条目 id 是否相同）折叠为一条，并在
   `duplicates` 中留痕；同一 `item` 绑定两条不同路线返回 409
   `batch_item_conflict`，且整批回滚。
4. **复检完成单向、不可退回。** 待复检条目经 `complete-handoff-recheck`
   登记一次终态复检（`verdict=cleared` 进入放行清单，`verdict=blocked`
   进入 `blocked_list`）后 `recheck_state=completed`；相同完成请求重试返回
   原记录（`replayed=true`，不新增事件），不同结论/操作人/备注返回 409
   `recheck_already_completed`。之后再次提交原批次只会回读已结算清单，不会
   重新分类或把条目放回待检；重启进程后状态同样保留。交接时即放行的条目
   为 `recheck_state=not_required`，不能再对其开启复检（409
   `recheck_not_open`）。

## 动作

所有动作同时是 CLI 子命令（`python3 -m service <action> --input …`）和
HTTP 动作（`POST /v1/actions/<action>`），与既有动作共享事务、审计与错误
契约。下表列出规范名与主要别名；另有 `sync-offline-batch`、`handoff-batch`、
`batch-handoff`、`upload-offline-batch`、`sync-field-batch`、`create-handoff`、
`get-handoff-manifest`、`handoff-report`、`handoff-summary`、
`complete-recheck-item`、`recheck-complete`、`finish-recheck`、
`mark-recheck-done`、`confirm-handoff-recheck`、`handoff-item-recheck`、
`list-handoff-batches`、`handoff-batches` 等别名注册到同一处理函数，行为
完全一致，完整清单以 `python3 -m service actions` 或 `GET /v1/actions` 为准。

| 动作 | 作用 |
| --- | --- |
| `submit-offline-batch`（`submit-handoff-batch`、`offline-batch-handoff`、`handoff-offline-batch`、`ingest-offline-batch`、`receive-offline-batch`、`import-offline-batch`、`handoff-submit`） | 提交离线批次，去重、留存原结论、复算当前证据，返回完整清单（`created=true`）；同批重试返回已存清单（`created=false`） |
| `read-handoff`（`handoff-manifest`、`get-handoff`、`handoff-detail`、`handoff-lists`、`fetch-handoff`、`read-offline-handoff`） | 按 `batch`（或 `batch_id`）回读批次与两份清单 |
| `complete-handoff-recheck`（`complete-recheck`、`resolve-handoff-item`、`recheck-handoff-item`、`review-handoff-item`、`record-handoff-recheck`、`finish-handoff-item`） | 登记单条待复检条目的终态复检 |
| `list-handoffs`（`handoff-list`、`list-offline-batches`） | 分页列出批次及待复检/已完成计数 |
| `handoff-recheck-queue`（`handoff-review-queue`、`offline-handoff-queue`） | 跨批次列出仍在待复检的条目 |

## 批次输入

```json
{
  "batch": "crew-a-return-20261208",
  "crew": "雪松庭院一班",
  "device": "field-tab-07",
  "items": [
    {
      "item": "route-04",
      "version": 4,
      "outcome": "field_route_clear",
      "query": {"plot": "cedar-six", "route": [[10, 50], [50, 50]]},
      "result": {"outcome": "field_route_clear"},
      "signature": "可选的设备结果摘要"
    }
  ]
}
```

- `batch`：小写业务标识（1–56 字符，`[a-z0-9][a-z0-9._-]{0,55}`），也接受
  `batch_id`/`handoff` 字段名。
- `items`（也接受 `entries`/`routes`）：1–100 条；每条 `item`（也接受
  `item_key`/`route_id`/`check_id`/`case`/`case_id`/`id`）为批次内条目 id；
  省略 id 时按规范化路线指纹派生稳定键（`route-<hash>`）。`query` 是与
  `route-cemetery-access` 相同的 `{plot, route}`，也可把 `plot`/`route` 平铺
  在条目上。
- `version`（也接受 `device_version`/`map_version`，或嵌套在
  `result.version`）是设备采用的图则版次，必须是服务中已存在的发布版次
  （`0` 除外）；`outcome`（也接受 `status`/`conclusion`，或嵌套在
  `result.outcome`/`result.status`）是设备保存的结论代码。
- `crew`、`device` 可选（最长 80 字符）；`result`（设备完整结果快照）与
  `signature` 可选，原样留存并在回读条目的 `device.result`/`device.signature`
  中返回。

## 清单响应

`submit-offline-batch` 与 `read-handoff` 返回同一清单结构：

```json
{
  "batch": "crew-a-return-20261208",
  "status": "awaiting_recheck",
  "synced_version": 5,
  "incident_sequence": 1,
  "counts": {"entries": 7, "items": 6, "duplicates": 1,
             "released_at_handoff": 3, "pending_recheck": 3,
             "recheck_cleared": 0, "recheck_blocked": 0, "release_total": 3},
  "release_keys": ["route-01", "route-02", "route-03"],
  "recheck_keys": ["route-04", "route-05", "route-06"],
  "blocked_keys": [],
  "release_list": [ { "item": "route-01", "version": 4, "outcome": "field_route_clear",
                      "device": {"version": 4, "outcome": "field_route_clear"},
                      "current_version": 5, "current_outcome": "field_route_clear",
                      "disposition": "released", "reason": "unchanged_clear",
                      "recheck_state": "not_required", "state": "released",
                      "query": {"plot": "cedar-six", "route": [[5, 10], [55, 10]]},
                      "current": { "outcome": "field_route_clear", "matches": [] } } ],
  "recheck_list": [ /* 同样的条目 DTO，含 reason 与 current 复算结果 */ ],
  "blocked_list": [],
  "duplicates": [ {"ordinal": 7, "item_key": "route-03", "reason": "duplicate_item"} ],
  "items": [ /* 全部六条去重后条目 */ ]
}
```

条目 `reason` 取值：

| reason | 含义 | 清单去向 |
| --- | --- | --- |
| `unchanged_clear` | 设备结论为放行，且当前版次与设备版次回放均为 `field_route_clear` | 放行 |
| `new_closure` | 当前被设备版次之后新增/变更的 `closed` 封闭记录压住 | 待复检 |
| `work_bounds_conflict` | 当前与既有作业边界冲突（非新增封闭） | 待复检 |
| `source_warning` | 路段仅余来源告警（`survey_review_required`） | 待复检 |
| `evidence_withheld` | 活跃纠正事件暂扣了证据（`evidence_withheld`） | 待复检 |
| `topology_review` | 缺前任/环/分叉等拓扑问题 | 待复检 |
| `plot_unpublished` | 当前版次没有该地块证据 | 待复检 |
| `outcome_discrepancy` | 当前已 clear，但设备结论或设备版次回放不一致 | 待复检 |

复检完成请求：

```json
{
  "batch": "crew-a-return-20261208",
  "item": "route-06",
  "operator": "recheck-lead",
  "note": "Warning resolved with the source team and route re-walked",
  "verdict": "cleared",
  "expected_version": 5,
  "expected_incident_sequence": 2
}
```

`verdict` 接受 `cleared`（别名 `confirmed`/`clear`/`pass`/`放行`/`合格`
等）或 `blocked`（别名 `closed`/`不通`/`封闭` 等）。
`expected_version`/`expected_incident_sequence` 可选；提供时必须等于当前
发布版次与纠正事件序列，否则 409 `stale_handoff_evidence`，与
`review-observation` 的乐观并发约定一致。响应返回条目终态、批次状态、
最新 `pending_keys`/`release_keys`/`blocked_keys` 以及完整 `manifest`。

## 六路线演练结果（`fixtures/offline-handoff.json`）

| 路线 | 设备 v4 结论 | 同步时 v5 复算 | 交接归类 | 复检结局 |
| --- | --- | --- | --- | --- |
| route-01 | `field_route_clear` | `field_route_clear`（未变） | 放行 `unchanged_clear` | 无需复检 |
| route-02 | `field_route_clear` | `field_route_clear`（路线不触界） | 放行 `unchanged_clear` | 无需复检 |
| route-03 | `field_route_clear` | `field_route_clear`（未变）；上传重复一次 | 放行 `unchanged_clear`，重复条目折叠 | 无需复检 |
| route-04 | `field_route_clear` | `route_intersects_work_bounds`，被 `closure-r4` 压住 | 待复检 `new_closure` | `blocked`（确认封闭） |
| route-05 | `field_route_clear` | `route_intersects_work_bounds`，被 `closure-r5` 压住 | 待复检 `new_closure` | `blocked`（确认封闭） |
| route-06 | `field_route_clear` | `survey_review_required`，仅 `source-warning-r6` 告警 | 待复检 `source_warning` | 告警经 `clear-evidence` 解除后 `cleared`，进入放行清单 |

原始 v4 版次与六条 `field_route_clear` 结论在所有回读、重试和重启后保持
不变。
