# 业务接口与发布契约

`POST /lunch` 接收对象。`text` 为查询内容，`context` 包含业务参数，`limit` 限制返回条数。
`session` 与正整数 `turn` 必须一起出现。只有运营角色可以显式回放 `at`。时间为 UTC Unix 秒，区间左闭右开。
请求中的角色字段不参与授权。HTTP 角色由凭证分配，CLI 的 `--role` 由已获本地数据库访问权限的操作员传入。

`GET /healthz` 返回健康状态和当前发布游标。`GET /routes` 列出所有路由。
`POST /lunch/batch` 接收最多 30 个无会话请求，返回逐条结果与汇总。
`POST /lunch/inspect` 返回查询归一、来源、许可过滤、召回和排序的统计，需要运营角色。

## 发布与回滚

`POST /publications` 需要 `expected_cursor`、`effective` 和 `patch`。
`records` 用于全量档案，`changes` 接收包含 `action`、`id`、`at` 的记录级事件。`upsert` 另带 `record`。
档案记录需要 `id`、`label`，可带 `begin`、`until`、`updated`、`text`、`tags`、`roles` 与 `meta`。
发布游标单调递增。SQLite 事务并发比较当前游标。冲突返回 409，运营员可查看 `GET /versions` 后重提。
回滚请求提供 `expected_cursor`、`generation`、`effective`。回滚产生新游标，保留中间发布历史。
回执包含游标、来源摘要、原因码、匹配证据和实际业务行动。需要转人工时 `status` 为 `manual-review`。

### 回滚幂等与运营确认

回滚请求可带 `idempotency_key`；未提供时以请求体规范摘要为键。同一回滚请求重试时返回首次回执
（`cursor`、`generation`、`digest` 与确认判定），不新增 `notices` 发布记录，也不重复落库确认。
`POST /rollback` 与 `cli rollback FILE` 共用该入口。

误发之后、回滚前后到达的运营判定保存在独立于版本快照的 `operational_events` 台账中，
回滚只恢复 `editions` 快照，不回退该台账。写入途径有三种，效果一致：

- 回滚请求内的 `confirmations` 列表（随回滚同一事务落库）；
- `POST /confirmations`（`cli confirm FILE`），按确认 `id` 去重；
- `POST /publications` 的 `patch.confirmations`（随发布写入运营台账，不进入档案快照）。

每条确认包含 `id`、`kind`（`stop-sale` 或 `resume-supply`，兼容 `停售/复供`、`withdraw/resume`
等别名）、`stall`（档口记录 id）、事件时间 `at`，以及可选的 `reason`、`record`（复供时核验过的
新菜单卡片）和 `menu_digest`（菜单内容绑定）。读取与回放按 `at <= 查询时间` 裁剪，保证按原时间
同输入回看时只看到当时已生效的判定。

回滚投影规则（`mealrelay.operations`）：

- `stop-sale` 是持久墓碑：即使恢复的旧快照仍含该档口，也在检索前剔除，归因
  `confirmed-stop-sale`，不会随回滚复出。
- `resume-supply` 按内容绑定判定是否仍管⽤：
  - 携带核验过的 `record`（换菜后的新菜单）时，以该卡片作为覆盖档口继续供餐，绝不把确认套到
    旧菜上，判定 `resume-verified-menu-retained`；
  - 仅给 `menu_digest` 时，若与恢复快照中同档口卡片的内容摘要一致，确认继续有效
    （`resume-menu-matched`）；不一致则在历次发布版本中寻找摘要匹配且当时在效的核验卡片，
    找到则沿用（`edition-history`），找不到则判定确认在回退后失效，剔除该档口并归因
    `resume-confirmation-content-mismatch`，由既有择优链路决定是否转人工；
  - 无任何内容绑定且快照中无该档口时，归因 `resume-confirmation-binding-missing`。

判定结果随回滚回执的 `confirmations`、决策回执的 `operation_confirmations` 以及
`POST /lunch/inspect` 的 `operations` 段返回；`GET /confirmations` 与 `GET /operations`
可供运营核对。确认台账身份参与回执 `receipt` 身份计算，确认变更后不会复用旧检索回执。

## 身份与部署

`OPERATOR_KEY` 提供运营密钥。`READER_KEYS` 为 JSON 对象，键是读取密钥，值形如 `{"id":"reader-01","roles":["membership"]}`。
`--sample` 会加载演示角色和固定时钟，供本机操作。服务接收最大 512 KB 的请求体。持久化文件启用 SQLite WAL。
具体的档案字段、查询、变更与业务状态可以查看本工程自带的数据文件。
