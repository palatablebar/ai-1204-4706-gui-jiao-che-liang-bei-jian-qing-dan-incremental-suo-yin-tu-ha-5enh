# 系统契约与数据规范 (`spare_bom_index`)

## 1. 业务对象与流转拓扑

本系统围绕**轨交车辆备件图号变更集 → 分代混合索引视图与废止回滚证明**构建七段式无环模块流水线：

```text
bom_normalizer (M1)
   ├──► posting_builder (M2) ──► generation_lock (M3)
   ├──► drawing_annulment (M4) ◄─────────┘
   ├──► multi_field_probe (M5) ◄── M2, M3
   │          └──► drift_verifier (M6) ◄── M3, M4
   └──────────────────────────────► depot_manifest (M7) ◄── M3, M4, M6
```

跨模块导入仅允许访问公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止穿透任何模块的私有计算文件。

## 2. SQLite WAL 持久化模型 (`src/spare_bom_index/core/bom_store.py`)

| 数据表 | 主键 | 核心字段 | 跨模块传播职责 |
|---|---|---|---|
| `lock_state` | `scope` (`active_bom`) | `active_generation_id`, `lock_version`, `active_digest`, `policy_digest` | 乐观锁原子 CAS 锚点，驱动检索缓存失效判断 |
| `generations` | `generation_id` | `parent_generation_id`, `changeset_id`, `lock_version`, `index_digest`, `status`, `payload_json` | 不可变分代混合索引快照，支持秒级回滚 |
| `alias_equivalences` | `alias_code` | `canonical_code`, `group_hash`, `updated_generation_id` | 多厂商旧图号到标准图号的确定性等价映射（写入期累计视图，供后续分代归并） |
| `generation_alias_closure` | `generation_id` | `alias_map_json`, `updated_at` | 每个不可变分代提交时冻结的完整别名闭包（`alias -> 当选规范图号`），检索/废止/环检按激活世代绑定读取；回滚后高代别名立即失效 |
| `substitution_edges` | `(generation_id, source_drawing, replacement_drawing)` | `reason` | 分代替代有向图边集（提交时已按当代表名闭包归一化），防环检测与可用替代追踪 |
| `annulment_tombstones` | `tombstone_id` | `order_id`, `canonical_drawing`, `affected_part_ids_json`, `effective_generation_id`, `active` | 持久废止墓碑，检索时强制过滤已废止图号 |
| `retrieval_cache` | `query_fingerprint` | `generation_id`, `active_digest`, `policy_digest`, `response_json`, `hit_count` | 绑定世代与生效摘要的检索缓存，不匹配即拒绝重算 |
| `depot_manifests` | `manifest_id` | `event_type`, `generation_id`, `lock_version`, `prev_proof_hash`, `proof_hash`, `summary_json` | 从 `GENESIS` 起的 SHA-256 哈希链车辆段台账 |

## 3. 生效摘要与版本传播规则

每次分代提交、图号废止或指针回滚都在 `BEGIN IMMEDIATE` 事务中原子递增 `lock_version`，并重新计算：

```text
active_digest = SHA256({
  "generation_id": active_generation_id,
  "index_digest": generation.index_digest,
  "policy_digest": generation.policy_digest,
  "tombstones": sorted(active_tombstone_canonical_drawings)
})
```

当 `drawing_annulment` 写入墓碑或 `generation_lock` 切换世代后，`lock_state.active_digest` 立即变化：
- `multi_field_probe.search()` 在命中 `retrieval_cache` 前严格校验 `(generation_id, active_digest, policy_digest)` 三元组；任一不等即标记 `stale_cache_rejected=True` 并基于当前活跃墓碑重算。
- `drift_verifier.audit_cache()` 可离线巡检并清理仍携带陈旧世代或已废止图号的缓存行。

### 3.1 高优前缀别名升格与世代绑定闭包规则（TRAP-58）

新分代引入更高优先级前缀（策略 `canonical_prefix_priority`：`CRH > FXD > CR400 > BJC > TB`）的别名后，并查集当选代表元升格为新高优图号。系统采用「提交期冻结闭包 + 读取期身份展开」而非全表写入迁移或查询期递归展开：

1. **闭包随分代冻结**：每次提交把当次 `AliasEquivalenceReport.alias_to_canonical` 完整扁平闭包写入 `generation_alias_closure`（与 `generations` 同一事务）；`alias_equivalences` 仍保留累计写入视图供后续分代归并。
2. **墓碑按身份联动而非改写**：检索与废止影响扫描以激活世代闭包把每条活跃墓碑的 `canonical_drawing` 展开为等价身份集合（含文档 `canonical_drawing_code` 与 `vendor_aliases`）。先废止旧规范图号、后经新分代升格时，原废止备件在新高优图号与旧图号查询下均不可召回；墓碑行本身不被重写，改动面仅限新增闭包表。
3. **跨代环按闭包归一**：`GenerationLockService.commit_generation()` 合并父代边与增量边后，先用新分代闭包归一化全部端点再做三色 DFS；仅在别名归一后闭合的跨代环同样抛出 `SubstitutionCycleError`（HTTP `422`，返回归一化环路径），且拒绝发生在持久化之前，激活指针与锁版本不变。通过校验的归一化边集作为该子分代的完整边快照落库，父代边历史行保持不变。
4. **回滚即别名失效**：所有读取路径（检索、废止解析、回滚存活统计、安全回滚规划）按**目标/激活世代**读取 `generation_alias_closure`；回滚到旧分代后，高代引入的别名不在旧闭包中，不得改写旧查询的规范图号、`drawing_prefix` 属性特征或召回结果。

## 4. HTTP 诊断 API 契约 (`src/spare_bom_index/server.py`)

| 方法 | 路径 | 说明 | 关键错误码 |
|---|---|---|---|
| `GET` | `/healthz` | 服务存活与 SQLite 当前激活世代/锁版本 | `200` |
| `GET` | `/routes` | 返回全部已注册路由清单 | `200` |
| `GET` | `/api/state` | 查询当前锁状态、活跃墓碑与最新证明单 | `200` |
| `GET` | `/api/generations` | 按锁版本顺序列出所有历史世代 | `200` |
| `GET` | `/api/manifests` | 返回车辆段台账与哈希链核验结论 | `200` |
| `POST` | `/api/commit` | 提交基线或增量备件变更集 | `200`, `409` 乐观锁冲突, `422` 替代环依赖 |
| `POST` | `/api/annul` | 应用图号废止令并计算安全回滚建议 | `200`, `400`, `409` |
| `POST` | `/api/rollback` | 回滚激活世代指针并清理陈旧缓存 | `200`, `400`, `409` |
| `POST` | `/api/search` | 执行绑定激活世代的多路混合检索 | `200`, `400` |
| `POST` | `/api/audit` | 执行指纹、缓存新鲜度与召回漂移审计 | `200` |

## 5. 策略配置 (`configs/depot_policy.json`)

策略文件定义了 BM25F 五字段权重与长度归一化参数 `b`、七项结构属性向量权重、RRF/分位数融合权重、Softmax 温度、召回退化阈值及标准图号前缀优先级（`CRH > FXD > CR400 > BJC > TB`）。
