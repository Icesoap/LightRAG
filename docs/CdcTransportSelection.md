# CDC 采集与传输选型：NATS JetStream vs Java 胶水

> 目的：澄清「NATS JetStream 与 Java 胶水怎么选」，给出可落地的组合与决策建议。
> 现有实现见 [`CdcToLangFlow.md`](./CdcToLangFlow.md)：Java 内嵌 Debezium 采集器 + RabbitMQ + Python 薄消费者。

## 1. 背景与范围

「NATS JetStream」与「Java 胶水」**不在同一层**，通常配合而非二选一：

- **采集层**：把数据库变更（Oracle LogMiner / SQL Server CDC）读出来、归一化、投递出去。本文所指 **Java 胶水 = 内嵌 Debezium Engine 的自研采集进程**（即仓库 `cdc/collector`）。
- **传输层**：承载事件的队列/流，**NATS JetStream** 或 **RabbitMQ**。

两者唯一的耦合点，也是本选型的关键：

> **Debezium Server 提供原生 NATS JetStream sink（可以「配置即用」，省去自研 Java 胶水）；但没有 RabbitMQ sink（选 RabbitMQ 就必须自研 Java 胶水）。**

因此真正的问题不是「NATS 还是 Java 胶水」，而是：

1. 要不要自定义「归一化事件契约」（把源表列映射成 `doc_id/file_path/content_hash/doc_version/metadata`）；
2. 传输层选 NATS JetStream 还是 RabbitMQ；
3. 采集端用 Debezium Server（配置化）还是内嵌 Debezium Engine（Java 胶水，可控）。

## 2. 结论先行（TL;DR）

- **默认推荐（首期）：保留现状 —— Java 胶水 + RabbitMQ。** 归一化契约已在 `EventNormalizer` 落地，重试/DLQ/幂等开箱即用，风险最低。
- **想「几乎零 Java 代码」且能接受 Debezium 原生消息格式 → NATS JetStream + Debezium Server（NATS sink）。** 这是唯一能去掉自研采集器的路径。
- **想轻量化但仍要现有归一化契约 → 保留 Java 胶水，把传输层换成 NATS JetStream**（需自建重试/DLQ 语义）。
- RabbitMQ 没有任何官方 Debezium sink，**这决定了「RabbitMQ 必须配 Java 胶水」**。

## 3. 四种组合对比

| 组合 | 组件 | 自研 Java | 归一化能力 | 重试 / DLQ | 运维成本 |
|---|---|---|---|---|---|
| **C1** Java 胶水 + RabbitMQ（现状） | collector + RabbitMQ + consumer | 需要（已有） | 强（列映射→契约） | DLX + TTL 重试 + DLQ，开箱即用 | 中（RabbitMQ 容器 + 管理台） |
| **C2** Java 胶水 + NATS JetStream | collector + NATS + consumer | 需要（已有） | 强 | 需用 `max_deliver`/`ack_wait`/`nak(delay)` + 死信 stream 自建 | 低（单二进制） |
| **C3** Debezium Server + NATS sink | Debezium Server + NATS | 基本不需要 | 弱（原生 envelope） | 同 C2，需自建 | 最低 |
| **C4** Debezium Server + Kafka（参照） | Debezium Server + Kafka | 不需要 | 弱（原生 envelope） | Kafka 生态完善但重 | 高（不在轻量化目标内） |

## 4. 维度对比

| 维度 | C1 Java胶水 + RabbitMQ | C2 Java胶水 + NATS | C3 Debezium Server + NATS sink |
|---|---|---|---|
| 是否需自研 Java | 是 | 是 | 否（配置化） |
| 归一化（doc_id/pointer/hash/metadata） | 强：`EventNormalizer` 按 `mappings.properties` 提取 | 强（同左） | 弱：只发 Debezium 原生 envelope，需下游自行解析或加 normalizer |
| 消息契约 | 自定义归一化 JSON | 同左 | Debezium envelope（`before/after/op/source`） |
| 投递语义 | 持久化 + publisher confirm + 消费端 ack → 至少一次 | 持久化 stream + ack → 至少一次 | 同左 |
| 发布端去重 | 无原生，靠消费端 `doc_id+content_hash` 幂等 | `Nats-Msg-Id` + stream `duplicate_window`（默认约 2 分钟）可补强 | 取决于 sink 是否透传 Msg-Id |
| 重试 | DLX + TTL 队列自动回流 | 需自建：`max_deliver` + `ack_wait` + `nak(delay)` 或独立 retry stream | 同左，需自建 |
| 死信 DLQ | `x-dead-letter-exchange` + 独立 DLQ，开箱即用 | 无内建 DLX；到 `max_deliver` 后靠私有死信 subject/stream 承接 | 同左，需自建 |
| 路由模型 | exchange/queue/binding + routing key | subject + 通配符（`*`、`>`）+ stream filter | 由 sink 决定（通常按 destination 映射到 subject） |
| 单文档顺序 | 单消费者 + `prefetch=1` + per-doc 锁 | 顺序订阅（单 consumer、`max_ack_pending=1`）+ per-doc 锁 | 取决于 sink 与 consumer 配置 |
| 运维/管理台 | Management UI（15672）成熟 | `nats` CLI / nats-box；可视化需第三方 | 最小：无独立管理台需求 |
| 资源占用 | 中（Erlang VM 容器） | 低（Go 单二进制） | 低 |
| 客户端/团队技能 | Python `aio-pika`、Java `amqp-client` | Python `nats-py`、Java `jnats` | 无需编写客户端，只用配置 |
| 成熟度/生态 | 极高，排障资料多 | 高，云原生场景常用 | 中（sink 需按版本确认参数） |

## 5. 关键事实与「需确认」项

1. **Debezium Server 无 RabbitMQ sink** —— 已确认。故路线 C1/C2 的采集端必须是自研 Java 胶水（内嵌 Debezium Engine），RabbitMQ 无法「配置即用」。
2. **Debezium Server 是否有 NATS JetStream sink** —— 已知其提供 NATS JetStream sink（如 `debezium.sink.nats-jetstream.*` 风格的配置）。**具体模块名与参数请按所用 Debezium 版本核实**（本文受离线环境限制未在线核验）。若目标版本缺少该 sink，则 C3 退化为 C2。
3. **JetStream 无内建 DLX** —— 死信/重试需自行设计：利用 consumer 的 `max_deliver` 上限 + committed `ack_wait`，再用 `nak(delay)`（较新版本支持延迟 NAK）或独立 retry stream 实现延时重试，最终转入私有死信 subject。相比 RabbitMQ 的 DLX + `x-message-ttl` 队列，实现工作更多。
4. **NATS sink 只发 Debezium 原生 envelope** —— 若坚持现有归一化契约（`intent`、`doc_id=业务ID`、`file_path` 指针、`content_hash`/`doc_version`），仍需一个 normalizer：
   - 保留少量 Java 胶水做转换；或
   - 改造 Python 消费者直接解析 Debezium envelope（把列映射挪到消费端）。
5. **发布端去重差异** —— RabbitMQ 无原生去重，当前依赖消费者 `processed_event` + `doc_state`（见 `idempotency.py`）；JetStream 的 `Nats-Msg-Id` + `duplicate_window` 可减少重复投递，但不能替代消费端幂等（跨窗口重放仍需消费者去重）。

> 说明：本文所有「现状」描述均对应仓库现有实现（见第 8 节）。

## 6. 与现有脚手架的迁移影响（若将来切换）

### 6.1 保留 Java 胶水、传输层 RabbitMQ → NATS（路线 C1 → C2）

事件契约与业务处理基本不变，改动集中在传输适配层：

- `cdc/collector/.../RabbitPublisher.java` → 新增 NATS 发布器（`jnats`），`publishBatch` + JetStream `PublishAck` 取代 publisher confirm；
- `cdc/consumer/cdc_consumer/amqp.py` / `topology.py` → 改为 NATS 客户端：声明 stream/consumer，用 ack/`nak(delay)`/`max_deliver` 复刻重试与死信；
- `cdc/consumer/cdc_consumer/handler.py` 的 `_to_retry` / `_to_dlq` 改为 NAK / 转入死信 subject；
- `docker-compose-cdc.yml`、`cdc/.env.cdc`：`rabbitmq` 服务换 `nats`（`-js` 开启 JetStream），连接串换 `nats://`；
- `cdc/consumer/tools/requeue_dlq.py`：改为从死信 stream 重放。
- **不变**：`models.py` 归一化契约、`idempotency.py` 幂等、`routes.py` 路由、LangFlow/LightRAG 客户端。

### 6.2 去 Java 胶水、用 Debezium Server + NATS sink（路线 C3）

- 删除 `cdc/collector` 自研代码，改用 Debezium Server 发行包 + 每库一个配置文件；
- NATS subject 规划（按 `topic.prefix.schema.table`）；
- Python 消费者改造：要么解析 Debezium envelope，要么保留一个独立 normalizer 服务；
- 丢失「单进程多库 / 列映射归一化」的便利，需在别处补回。

## 7. 决策建议与触发切换的条件

**默认保持 C1（Java 胶水 + RabbitMQ）**，除非出现以下明确信号：

| 信号 | 倾向 |
|---|---|
| 明确要求「极致轻量、单二进制、少一个重容器」 | C2 NATS JetStream（保留胶水） |
| 团队想「零自研 Java、纯配置接入」且能接受原生 envelope | C3 Debezium Server + NATS sink |
| 已重度使用 NATS、已有 JetStream 运维经验 | C2 / C3 |
| 更看重开箱即用的 DLQ/管理台、排障资料与团队熟悉度 | C1 RabbitMQ |
| 需要自定义 `doc_id/pointer/hash` 归一化且不想改消费者 | C1 / C2（保留 Java 胶水） |

**一句话**：采集端是否需要「自定义归一化」决定了要不要 Java 胶水；传输端是否愿意「自己搭重试/DLQ」决定了选 NATS 还是 RabbitMQ。

## 8. 参考（仓库内）

- 现有架构与拓扑：[`CdcToLangFlow.md`](./CdcToLangFlow.md)
- 采集器归一化契约：`cdc/collector/src/main/java/com/example/lightrag/cdc/EventNormalizer.java`
- RabbitMQ 发布实现：`cdc/collector/src/main/java/com/example/lightrag/cdc/RabbitPublisher.java`
- 消费者重试/DLQ/幂等：`cdc/consumer/cdc_consumer/topology.py`、`amqp.py`、`handler.py`、`idempotency.py`
- 部署与环境：`docker-compose-cdc.yml`、`cdc/.env.cdc.example`
- 外部资料请参考「Debezium Server Sinks」「NATS JetStream Consumers/Streams」官方文档（以所用版本为准）。
