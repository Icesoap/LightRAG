# CDC → RabbitMQ → LangFlow 接入方案

> 状态：设计文档 v1.0　日期：2026-12-11
> 目标：在 LangFlow 之前引入「数据库 CDC + 消息队列」，由源库变更自动驱动 LangFlow 解析并入库 LightRAG。
> 首期覆盖 Oracle、SQL Server；MySQL、PostgreSQL 用同一套模式扩展。

## 1. 背景与目标

当前链路（见 `docs/VectorChunkingSolution.md`）：

```
PDM/PLM 文档 → LangFlow 多模态解析 → POST /raganything/ingest → LightRAG 入库
```

LangFlow 被定位为「解析器」，只提供稳定 `doc_id`、`content_hash` 与变更意图，不做查重与存储。问题在于：**源系统的文档元数据变更目前没有自动、可靠地传到 LangFlow**，只能依赖人工触发或进程内 `BackgroundTasks`（重启即丢）。

本方案在 LangFlow 之前增加一层 CDC（Change Data Capture）+ 消息队列，做到：

- 源库（Oracle / SQL Server）文档表的 `insert/update/delete` 变更被捕获；
- 经 RabbitMQ 可靠缓冲，至少一次投递；
- 薄消费者把变更事件转成 LangFlow Webhook 请求，由 flow 解析并调用 `/raganything/ingest` 入库（删除走 LightRAG 删除接口）；
- 全链路可重试、可去重、可观测，单机可部署，不引入 Kafka 集群。

**非目标**：本方案不实现 LangFlow flow 本体、不做 LightRAG 存储改造、不保证端到端「恰好一次」；幂等由下游 `doc_id + content_hash` 承担。

## 2. 关键选型结论

### 2.1 为什么不用 Debezium Server / Kafka Connect

**Debezium Server 没有原生 RabbitMQ sink**。官方 sink 为 Kafka、Pulsar、Kinesis、Pub/Sub、Redis、HTTP、NATS。要同时满足「Debezium 采集 + RabbitMQ 队列 + 轻量」，采用：

> **内嵌 Debezium Engine 的 Java 采集进程（每库一个 connector）→ 直接发布到 RabbitMQ。**

- 单 JVM、无 Kafka/Kafka Connect/ZooKeeper，运维面最小；
- Debezium 官方 connector 覆盖 Oracle / SQL Server / MySQL / PostgreSQL；
- offsets 与 schema history 用**文件持久化**，不依赖 Kafka，进程重启可续；
- 开发人员会 Java 即可维护。

若后续更看重「零 Java 定制」，可替换为 `Debezium Server(HTTP sink) → 薄转发器 → RabbitMQ`，或直接把队列换成 NATS JetStream（Debezium Server 原生 sink）。本方案选择 RabbitMQ + Java 采集，以保留既有技术栈。

### 2.2 组件角色

| 组件 | 技术 | 职责 |
|---|---|---|
| cdc-collector | Java + Debezium Engine + amqp-client | 捕获变更、归一化、发布 RabbitMQ、提交 offset |
| RabbitMQ | 3.13 + management | 可靠缓冲、死信/重试/DLQ |
| cdc-consumer | Python + aio-pika + httpx | 取事件、去重、调 LangFlow Webhook / LightRAG 删除 |
| LangFlow Flow | LangFlow（外部） | 按 `file_path` 取文件、解析、调 `/raganything/ingest` |
| LightRAG / RAGAnything | 本仓库 | 入库、删除、状态查询 |

## 3. 总体架构与数据流

```
Oracle (LogMiner)  ─┐
                    ├─> cdc-collector (Java, Debezium Engine, 每库一实例)
SQL Server (CDC)   ─┘        │ 归一化：只发文档指针 + 元数据（不传正文/LOB）
                             ▼
                 RabbitMQ topic exchange  cdc.events
                    routing key = {alias}.{schema}.{table}
                             │
                             ▼
                 cdc-consumer (Python, 薄消费者)
                   ├─ c/u/r → POST LangFlow /api/v1/webhook/{flow_id}
                   │            └─ flow：取文件→解析→POST /raganything/ingest(mode=replace)
                   └─ d     → DELETE /documents/delete_document
```

三条必须坚守的不变量：

1. **CDC 只传文档指针 + 元数据**。Oracle LogMiner 对 CLOB/BLOB 捕获不完整，正文必须来自共享存储/对象存储（`file_path` 指针）。
2. **至少一次投递 + 下游幂等**。collector 在 RabbitMQ publisher confirm 后才提交 offset；consumer 在 LangFlow/LightRAG 返回 2xx 后才 ack；用 `doc_id + content_hash` 去重。
3. **单文档有序**。同一 `doc_id` 的 `c→u→d` 不能乱序。首期 consumer 单副本 + `prefetch=1`。

## 4. 事件契约

collector 把 Debezium 输出归一化为如下 JSON（`schema_version=1`）：

```json
{
  "schema_version": 1,
  "event_id": "erp_oracle:123456789:u:APP.DOCUMENTS:DOC-123",
  "op": "c",
  "source": {
    "db": "erp_oracle",
    "schema": "APP",
    "table": "DOCUMENTS",
    "ts_ms": 1733890000123,
    "scn": 123456789
  },
  "doc_id": "DOC-123",
  "file_path": "s3://doc-bucket/erp/DOC-123/v12.pdf",
  "content_hash": "sha256:9f2c...",
  "doc_version": 12,
  "metadata": {"doc_type": "DRAWING", "tenant_id": "T001"},
  "produced_at": "2026-12-11T08:00:01Z"
}
```

| 字段 | 规则 |
|---|---|
| `event_id` | `alias + 源位点(SCN/LSN) + op + schema.table + doc_id`；无位点时退化为 `doc_id + content_hash + ts_ms`。同时写入 AMQP `message_id`。 |
| `op` | Debezium `c/u/d/r` 原样保留；tombstone（value=null）丢弃。 |
| `doc_id` | 按 `mappings.properties` 的 `doc_id_columns` 从行值拼接（多列用 `|`），必须与 LightRAG 现有业务 ID 一致。 |
| `file_path` | 文档指针，非 LOB；Oracle 设 `lob.enabled=false`，只 include 必要列。 |
| `content_hash` / `doc_version` | 优先取源表列；缺失时用 SCN / `commit_lsn` 做单调变更检测。 |
| `metadata` | 配置的元数据列，原样透传（不含正文）。 |
| 消息大小 | collector 限制 `CDC_MAX_PAYLOAD_BYTES`（默认 64KB）；超限进 DLQ 并标记 offset 已处理，避免卡死。 |

`routing_key` 单独作为 AMQP 属性，等于 `{alias}.{schema}.{table}` 小写；`doc_id` 同时作为 `correlation_id`。

## 5. RabbitMQ 拓扑与投递语义

| 对象 | 类型/参数 | 说明 |
|---|---|---|
| `cdc.events` | topic, durable | collector 发布入口 |
| `q.cdc.langflow` | durable, `x-dead-letter-exchange=cdc.dlx` | 主工作队列，绑定 `#` |
| `cdc.dlx` | topic, durable | 死信/重试交换 |
| `q.cdc.retry` | durable, `x-message-ttl=30000`, `x-dead-letter-exchange=cdc.events`（不设 routing-key） | 延迟重试；TTL 到期按原 routing key 回到主交换 |
| `q.cdc.dlq` | durable | 最终失败队列；consumer 通过默认 exchange 投递 |

- 消息属性：`delivery_mode=2`（持久化）、`content_type=application/json`、`message_id=event_id`、`correlation_id=doc_id`；headers 带 `cdc.op`、`cdc.doc_id`、`cdc.alias`、`cdc.schema_version`。
- 发布确认：collector `confirmSelect()` + `mandatory=true` + return 监听；整批 `waitForConfirmsOrDie(timeout)` 成功后才 `markProcessed`。
- 重试：**禁止** `nack(requeue=True)` 紧循环；失败消息发到 `cdc.dlx`，经 `q.cdc.retry` 延迟后回流。达到上限进 `q.cdc.dlq`。
- 有序：首期单副本 + `prefetch=1`。若扩到多副本，必须开启 `x-single-active-consumer` 或引入共享去重/版本状态。

## 6. Java 采集器

### 6.1 构建与依赖

- Maven 单模块，`maven-shade-plugin` 打 fat jar；`io.debezium:debezium-bom` 统一版本。
- 依赖：`debezium-embedded`、`debezium-connector-oracle`、`debezium-connector-sqlserver`、`amqp-client`、`jackson-databind`、`slf4j+logback`，并显式声明 `ojdbc11`、`mssql-jdbc`。
- Docker 多阶段：`maven:3.9-eclipse-temurin-17` 构建 → `eclipse-temurin:17-jre` 运行（镜像内装 `curl` 供 healthcheck）。

### 6.2 生命周期

`ChangeConsumer.handleBatch(records, committer)`：

```
反序列化 → 归一化(-tomstone) → 批量 publish → publisher confirm
  → 成功：逐条 committer.markProcessed → markBatchFinished
  → 失败：抛异常，不提交 offset；engine 报错退出，容器重启后续传
```

SIGTERM：停止接收 → `engine.close()`（flush offset）→ 关闭 publisher/health；compose `stop_grace_period: 60s`。

### 6.3 状态持久化（避免 Kafka）

```
offset.storage=org.apache.kafka.connect.storage.FileOffsetBackingStore
offset.storage.file.filename=/var/lib/cdc/offsets/<alias>/offsets.dat
schema.history.internal=io.debezium.storage.file.history.FileSchemaHistory
schema.history.internal.file.filename=/var/lib/cdc/offsets/<alias>/schema-history.dat
key.converter=org.apache.kafka.connect.json.JsonConverter
value.converter=org.apache.kafka.connect.json.JsonConverter
key.converter.schemas.enable=false
value.converter.schemas.enable=false
```

### 6.4 connector 关键配置

```properties
# Oracle
connector.class=io.debezium.connector.oracle.OracleConnector
database.connection.adapter=logminer
schema.include.list=APP
table.include.list=APP.DOCUMENTS
column.include.list=APP.DOCUMENTS.DOC_ID,APP.DOCUMENTS.FILE_PATH,APP.DOCUMENTS.CONTENT_HASH,APP.DOCUMENTS.DOC_VERSION
lob.enabled=false
snapshot.mode=initial
topic.prefix=erp_oracle

# SQL Server
connector.class=io.debezium.connector.sqlserver.SqlServerConnector
database.names=PLM
schema.include.list=dbo
table.include.list=dbo.Documents
snapshot.mode=initial
topic.prefix=erp_sqlserver
database.encrypt=false
database.trustServerCertificate=true
```

表字段映射在 `config/mappings.properties`，例如：

```properties
mapping.erp_oracle.APP.DOCUMENTS.doc_id_columns=DOC_ID
mapping.erp_oracle.APP.DOCUMENTS.pointer=FILE_PATH
mapping.erp_oracle.APP.DOCUMENTS.hash=CONTENT_HASH
mapping.erp_oracle.APP.DOCUMENTS.version=DOC_VERSION
mapping.erp_oracle.APP.DOCUMENTS.metadata=DOC_TYPE,TENANT_ID
```

## 7. Python 薄消费者

- `aio-pika`（AMQP）+ `httpx`（HTTP）+ `aiosqlite`（去重状态）。
- 处理状态机：

```
收到 → 解析/校验(永久错误→DLQ)
     → processed_event 命中? ack
     → doc_state 版本不新/已删除? ack
     → per-doc Lock → op 路由
         d   : DELETE /documents/delete_document {doc_ids:[doc_id]}
                deletion_started→成功；busy→可重试
         c/u/r: POST LangFlow /api/v1/webhook/{flow_id}
     → 2xx：写 processed_event/doc_state → ack
     → 可重试(5xx/408/429/超时/连接失败/delete busy)：
            <max → 发 cdc.dlx(header x-retry-count+1) → ack；否则 → q.cdc.dlq → ack
     → 永久错误(400/401/403/404/422) → 直接 DLQ
```

- 幂等/版本（SQLite WAL，`/var/lib/cdc/state/state.db`）：

```sql
processed_event(event_id PK, doc_id, routing_key, received_at, outcome);
doc_state(doc_id PK, last_hash, last_version, last_position, last_ts_ms,
          deleted DEFAULT 0, last_track_id, updated_at);
```

同一 hash 且位点不新 → 跳过；`deleted=1` 且位点不新 → 跳过（避免重试复活已删文档）。`processed_event` 定期清理（如 30 天）。

## 8. LangFlow 与 LightRAG 契约

消费者发给 LangFlow：

```
POST {LANGFLOW_BASE_URL}/api/v1/webhook/{flow_id}
Header: x-api-key: <LANGFLOW_API_KEY>
        X-CDC-Event-Id / X-CDC-Routing-Key
Body: 归一化事件 + {"intent": "upsert"}
```

flow 内部：按 `file_path` 取文件 → 解析为 `content_list` / `markdown` / `bom` → 调：

```
POST /raganything/ingest   Header: X-API-Key: <LIGHTRAG_API_KEY>
Body: {content_list|markdown|bom, unique_id, file_source, mode: "replace", metadata?: {...}}
```

**兼容性**：`RAGAnythingIngestRequest` 为 `extra="forbid"`：除 `unique_id/file_source/mode/metadata` 与内容三选一外，其余字段（`content_hash/intent/event_id/op/...`）一律 422。可选的 `metadata`（值仅标量）已可用：`source_company/product_model/doc_type/doc_version` 4 个键可被查询侧 `metadata_filter` 过滤，其余键仅随记录保存。`content_hash/intent` 仍不收，追溯信息编码进 `file_source`：

```
cdc://erp_oracle/APP/DOCUMENTS/DOC-123?hash=sha256:...&v=12
```

**异步入库语义**：ingest 返回 2xx 只代表入队。要确认真正成功：
- 推荐 flow 轮询到 `PROCESSED` 再返回 200；或
- 消费者开启 `CDC_VERIFY_INGEST`，用 `POST /documents/paginated` 扫描 `id==unique_id` 的状态直到 `PROCESSED`。
- 不要只依赖 `/documents/track_status/{track_id}`（content_list 分支未透传 track_id）。

删除路径：消费者直接 `DELETE /documents/delete_document`（无需解析）；返回 `deletion_started|busy|not_allowed`。

## 9. 多库与多表扩展

- 采集：`cdc/collector/config/` 下每库一个 `*.properties`，每种库对应 Debezium connector；启动即多实例并行。
- 路由：`routing_key = {alias}.{schema}.{table}`；consumer 按 `routes.properties` 选 `flow_id`，支持 `*` 与 `default`。
- 多 flow 阶段：每个 flow 一个队列，精确/通配绑定，避免慢 flow 拖累其它表；拓扑不变。
- MySQL：`MySqlConnector`，binlog ROW + GTID + REPLICATION 权限、唯一 `server.id`。
- PostgreSQL：`PostgreSqlConnector`，`wal_level=logical` + 复制槽 + publication。

## 10. 部署

```bash
cp cdc/.env.cdc.example cdc/.env.cdc   # 填写连接串与密钥
docker compose -f docker-compose.yml -f docker-compose-cdc.yml --env-file cdc/.env.cdc up -d
```

新增服务：`rabbitmq`、`cdc-consumer`、`cdc-collector`。网络要点：

- LangFlow 在宿主：`http://host.docker.internal:7860`；在同 compose：`http://langflow:7860`。
- LightRAG 在根 compose：`http://lightrag:9621`。
- Oracle/SQL Server 在宿主：`host.docker.internal`（compose 已加 `extra_hosts: host-gateway`）。
- 文档存储卷必须同时挂给 LangFlow 与 LightRAG（图片路径场景）。

> 注意：仓库 `.gitignore` 忽略 `docker-compose.*.yml`、`.env`、`data/`，故 overlay 命名为仓库根目录的 `docker-compose-cdc.yml`（不被忽略，且相对路径以仓库根为基准），密钥文件为 `cdc/.env.cdc`（已加入 `.gitignore`）。

## 11. 可观测性与运维

- collector：`/healthz`（各 connector 存活 + AMQP 状态）、`/metrics`（发布数、失败数、最后事件时间）。
- consumer：`/healthz`、`/metrics`；结构化日志带 `event_id`/`doc_id`/`routing_key`。
- RabbitMQ management（15672）：观察队列深度、DLQ；DLQ 排查后用 `cdc/consumer/tools/requeue_dlq.py` 回灌。
- 关键告警：DLQ > 0、connector 停止、consumer health DOWN、offset 文件长时间不更新。

## 12. 数据库前置条件

Oracle 与 SQL Server 的 preflight 脚本见 `cdc/sql/oracle-preflight.sql`、`cdc/sql/sqlserver-preflight.sql`。

**Oracle 要点**：`ARCHIVELOG` + `FORCE LOGGING`；`ADD SUPPLEMENTAL LOG DATA`（必要时 ALL COLUMNS）；账号需 `CREATE SESSION`、`LOGMINING`、`SELECT ANY TRANSACTION`、`EXECUTE ON DBMS_LOGMNR` 及 `V$*` 查询权限；PDB 场景设 `database.pdb.name`；LOB 列不进 `column.include.list`。

**SQL Server 要点**：`EXEC sys.sp_cdc_enable_db;` + 每表 `sys.sp_cdc_enable_table`；SQL Server Agent 必须运行；账号具备读取 CDC 表权限；`database.encrypt=false`、`database.trustServerCertificate=true`（开发环境）。

## 13. 后端兼容缺口

| 方案 | 做法 | 改动 |
|---|---|---|
| A（首期推荐） | `content_hash/version/source` 编码进 `file_source`；flow 内剥离非 ingest 字段 | 零后端改动 |
| B | 元数据放 flow 内部变量/外部表，ingest 只收 `unique_id/file_source/mode` | 零后端改动 |
| C（可选） | 给 `RAGAnythingIngestRequest` 加可选 `metadata`（`source_company/product_model/doc_type/doc_version` 等标量）→ 已实现；仍余 `content_hash/intent`（hash 相同提前返回 `duplicated`） | 小，需回归 |

另两个必须知晓的行为：
- ingest 2xx 仅代表入队；
- `mode=replace` 先删后写，存在「旧已删、新未成」窗口，flow 应确保解析成功后再 ingest。

## 14. 端到端验证

1. 跑 Oracle/SQL Server preflight，确认归档/补充日志/CDC/Agent/权限全满足。
2. 起 `rabbitmq`，15672 确认 `cdc.events / q.cdc.langflow / q.cdc.retry / q.cdc.dlq` 存在。
3. 起 `cdc-consumer`，`curl localhost:8081/healthz` = 200。
4. 起 `cdc-collector`，`/healthz` 两 connector running；offset 卷生成 `offsets.dat` + `schema-history.dat`。
5. 源库插入一条文档指针记录 → collector 日志 `op=c` → 队列 +1 → consumer 转发 LangFlow。
6. LangFlow 运行记录显示 flow 调 `/raganything/ingest` 返回 `success`。
7. `POST /documents/paginated` 按 `unique_id` 查到 `PROCESSED`；`POST /raganything/query` 能检索新内容。
8. 更新该行 → `op=u`，`mode=replace` 生效、无重复块。
9. 删除该行 → `op=d`，删除接口 `deletion_started`，文档最终消失。
10. 故障演练：停 LangFlow → `q.cdc.retry` → 上限后 DLQ → 恢复后回灌成功。
11. 重启演练：停 collector 造变更再启 → 从文件 offset 续传无丢失。
12. 顺序演练：同 `doc_id` c→u→d → 最终为删除，旧 upsert 不复活。

## 15. 风险与限制

- Debezium connector 版本需与 JDK 17、数据库版本匹配；Oracle LogMiner 权限/归档是主要外部阻塞项。
- Oracle LOB 捕获不可靠 → 强制走 `file_path` 指针。
- 至少一次投递 → 下游必须幂等（`doc_id + content_hash`）。
- `mode=replace` 的删除窗口；需要更强一致性时再做「临时 doc_id + 成功切换」。
- 单副本消费保证有序，横向扩展前需引入共享去重/单活消费者。
- CDC 首次快照（`snapshot.mode=initial`）会对存量数据全量触发事件，需评估下游压力；必要时先用 `schema_only` 或按表分批。

## 16. 里程碑与待确认项

| 里程碑 | 内容 |
|---|---|
| M0 | 冻结事件契约、routing key、doc_id 规则、file_source 编码；确认外部依赖 |
| M1 | RabbitMQ compose + 拓扑 + consumer 骨架（health/DLQ/重试/转发桩） |
| M2 | Java collector 框架 + SQL Server connector 打通 |
| M3 | Oracle connector + preflight + 文件 offset 重启续传 |
| M4 | LangFlow flow 接 LightRAG：parse→ingest(replace)、删除、幂等/顺序/终态 |
| M5 | 故障演练、可观测性、文档、MySQL/PG 扩展说明 |

待确认（外部依赖）：
1. LangFlow 版本、Webhook 是否启用、`/api/v1/webhook/{flow_id}` 与认证头；
2. 每条路由对应的 `flow_id`，flow 是否负责轮询终态；
3. LangFlow / LightRAG API key 与鉴权开关；
4. 容器到 LangFlow/LightRAG/DB 的网络、端口、TLS；
5. Oracle 归档/补充日志/LogMiner/PDB；SQL Server 是否允许开 CDC、Agent 常开；
6. 源表契约：PK、`file_path`、`content_hash`、`doc_version`、`doc_id` 对齐；
7. 删除是硬删还是软删；
8. 文档存储位置及 LangFlow、LightRAG 是否能访问同一路径；
9. `column.include.list` 清单、RabbitMQ 凭据/vhost/TLS、DLQ 回灌责任人；
10. 是否接受重复处理成本；DELETE 带 body 是否被网关拦截。
