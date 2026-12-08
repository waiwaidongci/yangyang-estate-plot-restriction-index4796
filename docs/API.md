# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 离线批次交接动作

现场班组回场同步的离线批次交接由 `submit-offline-batch` 一次提交，返回同一份
可回读清单（`release_list` 放行、`recheck_list` 待复检）；`read-handoff` 回读，
`complete-handoff-recheck` 登记终态复检，`list-handoffs` 与
`handoff-recheck-queue` 提供批次索引和跨批次待检队列。批次以 `batch` 为业务
幂等键，同批重试不产生重复；条目内重复路线按查询指纹折叠；复检完成单向不可退回。
完整字段契约、分类原因码与六路线演练见 [离线批次交接说明](HANDOFF.md)。
其余动作名可通过 `GET /v1/actions` 或 `python3 -m service actions` 获取
（交接动作另注册了 `submit-handoff-batch`、`handoff-manifest`、
`complete-recheck` 等别名）。
