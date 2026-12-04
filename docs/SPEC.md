# 地质岩芯样品编目索引契约规范（SPEC）

## 1. 领域模型与数据契约

### 1.1 钻孔岩芯样品记录（`CleanedCoreSample` / `ManifestSampleRow`）

| 字段 | 类型 | 约束与单位 | 说明 |
|---|---|---|---|
| `sample_id` | `str` | 非空唯一主键 | 岩芯样品编号，例如 `CORE-ZK204-003` |
| `borehole_id` | `str` | 非空大写规范化 | 钻孔编号，例如 `ZK-204` |
| `top_m` | `float` | `0.0 <= top_m < bottom_m` | 岩芯段顶深（米），半开区间左端点（含） |
| `bottom_m` | `float` | `bottom_m <= max_borehole_depth_m` | 岩芯段底深（米），半开区间右端点（不含） |
| `lithology` | `str` | 非空 | 岩性命名与蚀变特征 |
| `minerals` | `tuple[str, ...]` | 去重有序元组 | 主要伴生/蚀变矿物清单 |
| `bulk_density` | `float` | `[1.0, 8.5]` g/cm³ | 岩芯容重测量值 |
| `recovery_pct` | `float` | `[0.0, 100.0]` % | 岩芯采取率百分比 |
| `description` | `str` | UTF-8 文本 | 地质编录原始描述，保留精确字符跨度 |
| `batch_code` | `str` | 非空 | 编目批次号 |
| `state` | `str` | `active` / `retracted` | 清单记录生命周期状态 |
| `row_version` | `int` | `>= 1` 严格递增 | 乐观锁版本号，防陈旧更新覆盖 |

### 1.2 半开孔深区间语义

- 所有钻孔岩芯段与检索深度窗统一采用半开区间 `[top_m, bottom_m)`。
- 单点测深 `depth_m` 归属判定为 `top_m <= depth_m < bottom_m`。
- 两区间 `[a, b)` 与 `[c, d)` 的重合长度定义为 `max(0.0, min(b, d) - max(a, c))`。
- 相邻孔深分段如 `[0.0, 45.5)` 与 `[45.5, 120.0)` 在端点 `45.5` 交集为 `0.0`，连续切分后所有分桶重合米数总和严格守恒。

## 2. 倒排世代与勘误回滚状态机

1. **增量发布（`build_and_publish_epoch`）**
   - 校验阶段计算图 `BUILD_GRAPH` 无环。
   - 过滤 `state == 'retracted'` 及 Tombstone 集合，按 `segment_size` 切分不可变倒排分段。
   - 将原 `is_live = 1` 世代置零，插入新世代记录并清空旧内存缓存。
2. **缓存命中与配置失效（`acquire_index`）**
   - 缓存键由 `epoch:{epoch_id}|cfg:{digest_rerank_profile(profile)}` 唯一确定。
   - 任意切词开关或权重参数修改都会改变 `config_digest`，自动淘汰该世代旧配置缓存并重新物化索引。
3. **勘误撤回回滚（`execute_revert`）**
   - 校验 `errata_id`、`reason`、`retracted_sample_ids` 及 `target_epoch <= live_epoch`。
   - 将撤回样品状态标记为 `retracted` 并记入累积 Tombstone 集；从 `target_epoch` 恢复未被撤回样品为 `active`。
   - 主动清空倒排内存缓存并签发严格递增的新世代 `after_epoch > before_epoch`，持久化至 `errata_reverts`。

## 3. 数值稳定重排与空集评估约定

- **LogSumExp 与 Softmax**：计算 `scaled_i = logit_i / temperature`，先减去局部最大值 `peak = max(scaled)` 再指数求和，保证极端 `±500` 输入不产生 `Inf`/`NaN`，概率和恒为 `1.0`。
- **批不变性（Batch Invariance）**：批检索与批重排均对变长样本构造显式 `valid_mask`，仅在有效位上进行打分与归一化，禁止引入批内跨查询统计量，确保 `batch=1` 与混长拼批误差 `< 1e-6`。
- **空正样本与空命中评估**：
  - 标注正样本为空的查询记为 `status = "NO_POSITIVE_LABELS"`，对应单条指标为 `None` 并计入 `empty_positive_queries`，不参与除零运算。
  - 全部查询无正样本时批状态返回 `ALL_EMPTY_POSITIVES` 且宏/微平均归零，杜绝全负桶假高分。

## 4. 谱系快照与 HTTP / CLI 协议

### 4.1 原子 JSON 快照

- 每次 `PUBLISH`、`SEARCH`、`SEARCH_BATCH`、`REVERT`、`APPROVAL` 均记录至 SQLite `lineage_events` 并调用 `write_json_atomically`（同目录临时文件 + `fsync` + `os.replace`）落盘至 `CORE_INDEX_ARCHIVE_DIR`。
- 快照包含 `payload_sha256`、`epoch_id`、`revert_seq`、`config_digest`，可通过 `verify_snapshot_integrity` 随时核验文件未被截断或篡改。

### 4.2 HTTP 诊断接口（默认容器端口 `8000`，Compose 映射 `18325:8000`）

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 返回 WAL 状态、`live_epoch_id`、`config_digest`、`revert_seq` 与活跃样品计数 |
| `GET` | `/routes` | 返回全部已注册 HTTP 路由清单 |
| `GET` | `/api/epochs` | 返回历史世代列表与当前生效世代 |
| `GET` | `/api/lineage` | 返回谱系台账统计与最近谱系事件 |
| `POST` | `/api/ingest` | 接收 `records`、可选 `expected_versions`，完成清洗、落库与新世代发布 |
| `POST` | `/api/search` | 支持单条或 `queries` 批量半开孔深区间检索与重排；`include_samplable=true` 时附带可取样范围 |
| `POST` | `/api/revert` | 接收勘误撤回指令，执行世代原子回滚并写入谱系快照 |
| `POST` | `/api/approvals` | 提交来件核准单，按原盒粒度裁决放行/扣留；同一 `form_id` 重试幂等回放首次裁决 |
| `GET` | `/api/approvals?form_id=` | 查询已持久化的核准裁决，不存在返回 404 |
| `POST` / `GET` | `/api/samplable` | 按 `borehole_id + [top_m, bottom_m)` 返回可取样范围与扣留范围 |

### 4.3 CLI 子命令

- `serve`：启动多线程 HTTP 服务。
- `ingest`：清洗并入库 TSV 岩芯台账，输出清洗条数、隔离脏行、锁冲突与新世代信息。
- `search`：按孔深半开区间与岩性词元执行检索重排；`--include-samplable` 附带可取样范围报告。
- `revert`：根据勘误通知 JSON 执行撤回回滚。
- `approve`：提交来件核准单 JSON，输出盒粒度裁决的放行范围与扣留明细；重复提交同一 `form_id` 幂等回放首次裁决。
- `samplable`：查询钻孔孔深窗内可取样范围与扣留范围（含扣留原因）。
- `lineage`：查看谱系事件与快照完整性核验结果。
- `demo`：一键执行基线入库、增量发布、脏数据隔离、勘误撤回回滚、来件核准与谱系核验演示。

## 5. 来件核准与实物放行（M8）

### 5.1 核准单与编录记录契约（`ApprovalForm` / `ApprovalRecordInput`）

| 字段 | 类型 | 约束 | 说明 |
|---|---|---|---|
| `form_id` | `str` | 非空唯一主键 | 核准单号，幂等键：超时重试返回首次裁决 |
| `borehole_id` | `str` | 非空大写规范化 | 来件所属钻孔编号 |
| `submitted_by` / `note` | `str` | 可空 | 提交人与备注 |
| `records[].sample_id` | `str` | 单内唯一非空 | 编录样品编号 |
| `records[].top_m` / `bottom_m` | `float` | `0 <= top_m < bottom_m` | 编录孔深半开区间 |
| `records[].box_id` | `str` | 可空 | 岩芯原盒号；**为空表示实物不可定位** |
| `records[].box_top_m` / `box_bottom_m` | `float \| null` | 成对出现且 `box_top_m < box_bottom_m` | 原盒声明盒界；缺省时以盒内编录区间并集为准 |

### 5.2 裁决状态机（`submit_form`）

1. **幂等回放**：`approval_adjudications` 已存在同一 `form_id` 时，直接返回首次裁决并置 `idempotent_replay=true`，不新增任何核准记录；重试载荷与首次不一致时另置 `payload_mismatch=true` 告警，但仍以首次裁决为准。
2. **盒粒度裁决**：按 `box_id` 分组，原盒范围取声明盒界与盒内编录区间的并集。
   - 原盒区间与同钻孔**已核准放行**区间存在任一米数重合 → 盒内全部记录扣留（`HELD / OVERLAP_APPROVED`），并登记冲突的已核准样品编号；**不做深度算术劈盒**，跨重合区的原盒无法单独取出剩余岩芯，整盒扣留。
   - `box_id` 为空的记录 → 扣留（`HELD / BOX_UNLOCATABLE`），实物不可定位孔段一律不放行。
   - 其余记录 → 放行（`RELEASED`）。
3. **归属保护**：已核准放行归属只增不改；待核记录仅写入独立核准台账（`approval_records`），不回写 `core_samples` 清单，并发提交由 SQLite 写事务串行化，先裁决者即成为后者的已核准归属。
4. **裁决状态**：全部放行 `RELEASED`、部分放行 `PARTIAL_RELEASE`、全部扣留 `HELD`；放行范围为放行记录半开区间的相邻合并结果（端点相接即合并，总米数守恒）。
5. 首次裁决写入 `APPROVAL` 谱系事件与原子快照；幂等回放不重复记谱系。

### 5.3 可取样范围检索（`query_samplable`）

- 输入 `borehole_id + [top_m, bottom_m)`，仅由**已放行且实物可定位**（`decision=RELEASED` 且 `box_id` 非空）的编录记录合并裁剪生成 `samplable_ranges`，并回溯各段的贡献样品与原盒。
- 孔深窗内被扣留的记录合并输出为 `withheld_ranges`（含 `OVERLAP_APPROVED` / `BOX_UNLOCATABLE` 原因），**不得**作为可取样范围返回；未编录孔段同样不出现在可取样范围中。
