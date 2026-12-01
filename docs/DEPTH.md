# 业务模块与运行边界

## 功能模块

| 模块 | 业务模块 | 功能 | 核心代码 | 单元测试 |
|---|---|---|---|---|
| M1 | voucher_intake | 解析请求、约束与可检索词 | `src/mealrelay/voucher_intake/interpretation.py` | `tests/test_voucher_intake.py` |
| M2 | counter_feed | 按发布时钟选择当前版本 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py` |
| M3 | meal_channels | 编制候选与来源证据 | `src/mealrelay/meal_channels/ranking_signals.py` | `tests/test_meal_channels.py` |
| M4 | stock_withdrawals | 过滤不符合执行约束的记录 | `src/mealrelay/stock_withdrawals/restrictions.py` | `tests/test_stock_withdrawals.py` |
| M5 | lunch_mix | 择优与明确降级 | `src/mealrelay/lunch_mix/ordering.py` | `tests/test_lunch_mix.py` |
| M6 | handoff_board | 产出操作回执并汇总 | `src/mealrelay/handoff_board/outcome.py` | `tests/test_handoff_board.py` |
| M7 | operations | 回滚幂等、停售墓碑与复供内容绑定判定 | `src/mealrelay/operations/service.py` | `tests/test_rollback_confirmations.py` |

## 退化边界

| 边界 | 输入 | 风险 | 处理 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| TRAP-45 | 组合字符、全角符号与 Emoji 混排 | 重写前后无法定位原文 | 保留原文 Unicode 区间 | `src/mealrelay/voucher_intake/service.py` | `tests/test_voucher_intake.py::TestRequest::test_unicode_offsets` |
| TRAP-42 | 未来记录已到达但还未生效 | 提前参与结果 | 在读视图和候选来源按事件时间裁剪 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py::TestEdition::test_future_record_is_absent_at_query_time` |
| TRAP-26 | 旧游标与新游标竞争发布 | 覆盖当班变更 | 事务内对比游标并拒绝旧写入 | `src/mealrelay/counter_feed/service.py` | `tests/test_counter_feed.py::TestEdition::test_stale_publication_is_rejected` |
| TRAP-54 | 规则或档案切换后复用旧检索结果 | 用旧来源生成新回执 | 当前来源摘要与可见列表共同标识，发布和回滚重算 | `src/mealrelay/counter_feed/selection.py` | `tests/test_counter_feed.py::TestEdition::test_version_replay_restores_old_index` |
| TRAP-43 | 召回源空集 | 除零或误发一个兜底条目 | 明确零覆盖与空召回 | `src/mealrelay/meal_channels/service.py` | `tests/test_meal_channels.py::TestCandidate::test_empty_corpus_remains_defined` |
| TRAP-23 | 临时限制结束时刻 | 相邻窗口被重复禁用 | 使用半开窗口 | `src/mealrelay/stock_withdrawals/contracts.py` | `tests/test_stock_withdrawals.py::TestGate::test_half_open_control_window` |
| TRAP-19 | 全局和单记录限制同时命中 | 规则顺序改变处理结果 | 统一按阶段过滤并对结果归因 | `src/mealrelay/stock_withdrawals/service.py` | `tests/test_stock_withdrawals.py::TestGate::test_overlapping_rules_are_order_independent` |
| TRAP-53 | 长短和空查询混合批请求 | 候选统计相互影响 | 独立计算候选和排序证据 | `src/mealrelay/handoff_board/service.py` | `tests/test_handoff_board.py::TestWorkflow::test_online_and_separate_batch_agree` |
| TRAP-55 | 同一回退请求重试（含服务重启后） | 旧 `expected_cursor` 已移动导致 409，或重复插入 restore 发布记录 | 请求键（显式 `idempotency_key` 或请求体摘要）在写事务内去重，原样返回首次回执且不新增 `notices` | `src/mealrelay/ledger.py::CanteenJournal.rollback_request` | `tests/test_rollback_confirmations.py::RollbackScenario::test_same_rollback_request_retry_is_original_result_without_new_record` |
| TRAP-56 | 回退恢复旧快照后，误发后确认的停售/复供判定被快照覆盖，或新复供确认被套到未核验旧菜 | 已停售档口随回退复出；换菜复供被错误绑定到旧菜单 | 运营确认入独立台账并按事件时间裁剪；停售为持久墓碑；复供按菜单内容摘要/携带卡片校验，失配即剔除并归因，匹配的核验新菜单作为覆盖保留 | `src/mealrelay/operations/service.py` | `tests/test_rollback_confirmations.py::RollbackScenario::test_full_recovery_verdicts_and_guidance` |
| TRAP-57 | 按原时间、相同输入回看午市指引 | 新确认/新游标污染历史视图，或复用旧回执 | 读视图与确认台账统一按 `at` 裁剪；确认身份参与回执身份；同输入命中已封存回执 | `src/mealrelay/engine.py::LunchDesk._read` | `tests/test_rollback_confirmations.py::RollbackScenario::test_original_time_replay_reproduces_pre_incident_guidance` |

运营员可使用 inspect 查看切换前后的诊断。人工处理、禁售和权限缺失由服务使用同一套查询链路产生。
