# 向量库分块方案（工业私有知识库）

> 版本：v1.1　　日期：2026-12-10　　适用范围：RAGAnything + LightRAG + Neo4j + Milvus
> 定位：方案速览 + 技术落地参考（分层合一）。前半部分讲"做什么、为什么、值多少"，后半部分讲"怎么做、改哪里"。

---

## 1. 方案摘要

### 1.1 一句话结论

把现在的"文本瞎切 + 只能按整库检索"的 RAG，升级为一条**结构感知、可溯源、可过滤、知识图谱与本体增强、并对 BOM 等结构化工业数据走确定性查询**的私有知识库流水线。核心在于**分块重构 + 来源维度贯通 + 本体归一化 + BOM 结构化专线**四件事，其余（社区报告、语义扩展等）按需增强。

### 1.2 核心问题与对策（业务视角）

| 现状痛点 | 业务后果 | 本方案对策 |
|---|---|---|
| 分块按固定长度"一刀切"，切断标题/表格/句子 | 检索到的是"半句话"，答案不完整、易张冠李戴 | **结构感知 + 父子分块**：小块精检索、大块喂模型 |
| 无法按"来源公司"筛选 | 多公司数据混在一起，答案可能引用了隔壁公司的资料 | **来源维度端到端贯通 + 检索期过滤** |
| 引用只能到"文件"，到不了"哪一节" | 出了问题难追溯、难审计 | **溯源升级到小节级 + 强制标注引用** |
| BOM/规格等结构化数据被当文本切块 | 层级、数量、版本失真，工业场景不可接受 | **BOM 走原生图 + SPARQL 精确查询，数字不靠大模型生成** |
| 实体只按"精确同名"合并、无本体约束 | 同一部件多种叫法对应不上，知识碎片化 | **工业本体约束抽取 + 归一化 + 实体消歧** |

### 1.3 目标特性对照（需求 → 方案落点）

| 目标 | 方案落点（详见章节） |
|---|---|
| 准确率高 | 父子分块 + 上下文头 + 重排（§5、§9） |
| 高效 | 内容类型专用预算、缓存、分级模型（§5、§12） |
| 稳定 | 契约化接入、主键修正、幂等去重（§4、§5） |
| 应对复杂关系（BOM） | BOM 原生图 + RDF 推理（§8） |
| 可控 | 来源/产品/版本/类型过滤、弃答阈值（§6、§9） |
| 可信 | 结构化事实走确定性查询、弃答机制（§8、§9） |
| 可溯源 | 小节级引用、全文档链路（§9） |
| 杜绝幻觉 | 仅据上下文作答 + 引用 + 低置信度弃答（§9） |
| 答案质量 | 重排 + 完整小节上下文（§5、§9） |
| 对接 PDM/PLM/Solidworks/DelmiaWorks | 统一接入契约 + BOM 结构化专线（§4、§8） |
| 本体（Fuseki）如何落位 | **接入/抽取归一化为主，Fuseki 专管结构化推理**（§7） |

### 1.4 总体架构一图速览

![图1 总体架构](diagrams/01-overall-architecture.png)

> 图1：总体架构

### 1.5 三期价值与投入速览

| 阶段 | 交付价值 | 主要投入 |
|---|---|---|
| 一期：分块重构 + 来源过滤 | 答案更准、可溯源、可按公司过滤 | 分块器改造、Milvus/Neo4j schema 加字段、检索链路透传 |
| 二期：KG/本体增强 | 实体一致、跨文档知识串联、语义扩展召回 | 工业本体建模、抽取归一化、实体消歧 |
| 三期：BOM/工业软件结构化 | 层级/数量/版本 100% 可信、可对接 PDM/PLM | BOM 图建模、Fuseki 接入、结构化查询路由 |

### 1.6 成本与风险速览

- **主要成本**：LLM 抽取 token 成本上升（分级模型 + 缓存 + 本地 Ollama 缓解）；本体建模一次性投入；改嵌入模型需**重建索引**。
- **主要风险**：解析质量依赖 Langflow；实体消歧存在误差；本体范围易膨胀（需控制边界）。均见 §12 风险表与缓解。

---

## 2. 背景与目标

### 2.1 业务背景

公司希望打造一个对接 **PDM、Solidworks、DelmiaWorks、PLM** 等工业软件的**私有知识库**：把分散在工业软件与文档中的产品、BOM、工艺、规格、手册等知识统一沉淀，支持自然语言问答，且**数据不出内网、答案可信可追溯**。工业场景对"错一个数字、漏一个层级"的容忍度极低，这对 RAG 的**准确性、可信度、可溯源**提出了远高于通用场景的要求。

### 2.2 当前技术栈与数据流

**技术栈组件：**

| 组件 | 角色 | 现状 |
|---|---|---|
| **Langflow**（第三方） | 多模态解析、产出 Markdown | 当前以纯文本为主，格式后续扩展 |
| **RAGAnything** | 接收/拉取 md，多模态内容处理 | 文本被 `"\n\n".join()` 压平成一段后交给分块器 |
| **LightRAG** | 编排：分块、抽取、检索 | `chunking_by_token_size` 纯 token 定长切块 |
| **Milvus** | 向量库 | entities/relationships/chunks，无来源字段、检索无过滤 |
| **Neo4j** | 知识图谱库 | 节点/边带 source_id/file_path，无社区结构 |

**当前数据流（问题在图上一眼可见）：**

![图2 现状数据流](diagrams/02-current-dataflow.png)

> 图2：现状数据流

> 红色环节即本方案要重点解决的：**压平丢结构、定长瞎切、检索无过滤**。

### 2.3 本方案范围

- **重点**：向量库分块方案（核心）。
- **同步优化**：知识图谱构建、本体语义增强、BOM/工业软件结构化对接、反幻觉与溯源机制。
- **本方案只做"设计"**，不含代码实现；落地按 §12 分期推进。

---

## 3. 现状评估（基于代码核实）

> 以下结论均可在当前仓库对应代码行验证，是后续差距（gap）的依据。

**能力现状矩阵（速查）：**

| 能力 | 现状 | 目标 | 对应章节 |
|---|---|---|---|
| 分块 | 纯 token 定长切（1200/100），无结构边界 | 结构感知 + 父子分块 | §5 |
| chunk 主键 | 内容 MD5（跨文档串行） | `doc_id+section_path+order` | §5.4 |
| 来源过滤 | 无来源维度，检索无 filter | 端到端 `source_company` 贯通 | §6 |
| 溯源 | 仅到文件级（full_doc_id 被丢弃） | 小节级引用 | §9 |
| 图谱 | 精确同名合并、无本体、无社区 | 本体约束 + 消歧 + 社区（可选） | §7 |
| 结构化数据 | 无专门路径，BOM 当文本切 | 原生图 + RDF/SPARQL | §8 |

### 3.1 分块现状

- 分块函数 `chunking_by_token_size`（`lightrag/operate.py:100-163`）：**纯 token 定长滑动窗口**，默认 `chunk_token_size=1200`、`chunk_overlap_token_size=100`（配置项 `CHUNK_SIZE`/`CHUNK_OVERLAP_SIZE`，`lightrag/lightrag.py:314-319`）。
- 无标题/段落/表格/句子边界感知，可能在句子或表格中间截断。
- RAGAnything 解析后先把文本块用 `"\n\n".join()` 拼成一段（`raganything/utils.py` 的 `separate_content_with_page_map`），**标题层级与页面结构在切分前已丢失**；多模态块另行模板化（`modalprocessors.py`）。
- chunk 主键 = `chunk-<MD5(content)>`（`compute_mdhash_id`）——**跨文档相同内容命中同一行**，`full_doc_id` 只能记一个，溯源污染。

### 3.2 存储现状

- **Milvus**：三类 collection `<workspace>_entities / relationships / chunks`（`lightrag/kg/milvus_impl.py:407-493`）。
  - 标量索引仅 `entity_name`、`src_id`、`tgt_id`、`full_doc_id`（`:552-670`）；`source_id`、`file_path` 无索引。
  - `query()`（`:1494-1538`）**纯向量检索，无 filter 参数**，无法按来源/公司过滤。
- **Neo4j**：节点/边带 `source_id`、`file_path`（截断上限 300/100，`constants.py:69-83`）；**无社区结构**。
- workspace 隔离是**整库/标签级粗粒度**，无法在同 workspace 内做"按公司"子集过滤。

### 3.3 检索现状

- 模式：`local`（实体向量）/ `global`（关系向量）/ `hybrid` / `mix`（+chunk 向量）/ `naive`（仅 chunk 向量）（`lightrag/operate.py`）。
- `QueryParam`（`lightrag/base.py:84-169`）**无任何来源/公司/租户字段**。
- `full_doc_id` 在 `_get_vector_context`（`operate.py:3474-3528`）、`_merge_all_chunks`（`:3912-4011`）、`convert_to_user_format`（`lightrag/utils.py:3131-3252`）三处被丢弃 → 只能回 `file_path` 文件级；引用按 `file_path` 去重（`utils.py:3255-3318`）。

### 3.4 知识图谱 / 本体现状

- 抽取：prompt 抽取实体（name/type/description）与关系（src/tgt/keywords/description），`source_id` 由代码注入（`operate.py:450,524`）。
- 实体类型是通用软约束 `ENTITY_TYPES`（`constants.py:29-41`），无本体类型系统。
- 实体合并**仅精确同名**（`operate.py:1614` 起），无消歧。
- gleaning 实际只补一轮（`operate.py:2917-2993`）。
- **无本体 / RDF / SPARQL / Fuseki 能力**（全仓库检索确认）。
- **无社区报告**（global 用关键词关系检索，非社区摘要）。

### 3.5 差距小结

1. 分块无结构/语义边界，chunk 主键易串行。
2. 无"来源（公司）"维度，向量检索无过滤能力。
3. 溯源只能到文件级。
4. 图谱：无本体约束、无消歧、无社区摘要。
5. BOM/工业结构化数据无专门路径。

---

## 4. 总体架构与接入契约

### 4.1 分层架构

见 §1.4 总体架构图。六个处理层：**接入解析 → 分块 → 知识建模 → 存储 → 检索 → 生成溯源**，形成"接入一次、多路复用（文本/图谱/结构化）"的格局。

### 4.2 统一接入契约（把"来源"当一等公民）

入库支持两种内容形态——`markdown`（纯文本，**当前主用**）与 `content_list`（结构化多模态块）；两者都携带业务 `doc_id` 与溯源 `file_source`，来源元数据（`source_company` 等）为**拟扩展**字段。

#### 4.2.1 两种入参：markdown vs content_list

| 维度 | `markdown`（纯文本，当前主用） | `content_list`（结构化块，多模态） |
|---|---|---|
| 内容形态 | **一整段 Markdown 文本字符串** | 类型化块列表 `[{type, ..., page_idx}]` |
| 谁产出 | Langflow 解析后转为 Markdown | Langflow/解析器直接输出块 |
| 处理链路 | `insert_text_content` → `LightRAG.ainsert` → 按 token 切块 | `insert_content_list` → RAGAnything 多模态处理 |
| 适用 | 纯文本/表格为主（对应需求①现状） | 含图片/公式、需保留版面与页码 |
| 当前状态 | 已实现（`_ingest_markdown_job`，`raganything_routes.py:392-412`） | 已实现（`_ingest_content_list_job`，`raganything_routes.py:371-388`） |

#### 4.2.2 传 `markdown` 时，内容到底是什么

`markdown` 字段的值 = **整篇文档用 Markdown 语法写成的一个文本字符串**：标题用 `#`/`##`/`###` 表达层级；段落就是普通文本行；表格用 Markdown 管道表 `| ... |`；列表用 `-` / `1.`；公式用 `$...$` 或文本化。例如下面这段完整的规格书正文，本身就是 `markdown` 字段的值：

```markdown
# 风扇车 X1 技术规格书

## 1. 概述
风扇车 X1 用于厂房通风与工艺排风，额定电压 380V。（正文段落）

## 2. 技术参数
| 参数 | 数值 | 单位 |
|---|---|---|
| 风量 | 12000 | m³/h |
| 转速 | 1450 | rpm |

## 3. 关键物料清单（BOM）
| 层级 | 物料号 | 名称 | 数量 |
|---|---|---|---|
| 1 | FAN-001 | 叶轮总成 | 1 |
| 1.1 | FAN-001-01 | 叶片 | 8 |
```

**数据流**：这一整段字符串原样进 `insert_text_content` → `LightRAG.ainsert`，由分块器按 token 切成 chunk，再抽取实体/关系。**当前这条链路不做结构感知**（按固定 1200/100 token 滑窗切分，正是 §5 要改造的点——改用 Markdown 标题层级切块并保留 `section_path`）。所以"传 md"就是"传一整篇 Markdown 正文"。

#### 4.2.3 传 `content_list` 时，内容是什么

`content_list` 是一组带类型的块，每块含 `type` 与 `page_idx`，适合含图/公式/复杂版面的文档：

```jsonc
[
  {"type": "text",  "text": "1. 概述\n风扇车 X1 用于……", "page_idx": 0},
  {"type": "table", "table_body": "<table>...</table>",
                    "table_caption": ["表2 技术参数"], "page_idx": 1},
  {"type": "image", "img_path": "images/fig1.png",
                    "img_caption": ["图1 总装图"], "page_idx": 2}
]
```

RAGAnything 对表格/图片做类型化处理（图片走 VLM、表格保留结构）。对应需求①"后期格式可能扩展"，扩展只需新增块 `type`，不破坏链路。

#### 4.2.4 元数据与来源（现状 / 拟扩展）

- **现状**：`POST /raganything/ingest` 实际接受 `doc_id` + `file_source` + `mode` + 二选一内容（`RAGAnythingIngestRequest`，`extra="forbid"`，`raganything_routes.py:124-143`）。其中 `file_source` 即溯源来源 id。
- **拟扩展**：在请求体新增 `metadata`（`source_company` / `doc_type` / `doc_version` / `product_model` / `effective_date` / `lang`），透传至 `doc_status.metadata` 与 chunk 记录，供 §6 来源过滤使用。

拟扩展契约示例（`metadata` 为待新增字段）：

```jsonc
{
  "doc_id": "PDM-FAN-2024-0001",
  "file_source": "A公司/规格书/风扇车X1.pdf",   // 溯源来源
  "mode": "append",
  "metadata": {                                  // 拟新增，供来源过滤
    "source_company": "A公司",
    "doc_type": "spec",
    "doc_version": "1.3",
    "product_model": "风扇车-X1",
    "effective_date": "2024-06-01",
    "lang": "zh"
  },
  "markdown": "# 风扇车 X1 技术规格书\n\n## 1. 概述\n..."
}
```

> 多来源：一份实体/关系可能来自多家公司文档，用集合字段 `source_tags` 完整保留归属（见 §6）。

### 4.3 查重与增量覆盖（幂等入库）

**结论：权威查重与覆盖在 RAGAnything 程序阶段完成；Langflow 只负责提供稳定主键与变更意图。** 只有程序阶段能同时读写 Neo4j / Milvus / doc_status 并保证端到端一致；Langflow 端若自行判定去重会绕过 API，导致状态漂移。

#### 4.3.1 两侧职责分工

| 角色 | 职责 |
|---|---|
| Langflow（源头） | 提供稳定 `doc_id`（业务主键，如 图号+版本）、`content_hash`（内容指纹）、`doc_version`/`effective_date`、变更意图 `create/update/delete`；可选做轻量预去重，避免重复解析/传输 |
| RAGAnything（权威） | 按 `doc_id` + `file_source` 双路查重；比对 `content_hash` 判定 skip/replace；覆盖时先级联删除再重建；保证 KV / 向量 / 图 / 状态一致 |

#### 4.3.2 字段来源（doc_id / file_source / content_hash）

三个入口产生 `doc_id` 与 `file_source` 的方式不同、极易混淆，明确如下：

| 入口 | `doc_id` 怎么来 | `file_source` 怎么来 |
|---|---|---|
| 解析 `POST /raganything/parse` | 按内容算哈希：遍历 content_list 的 text/image/table/equation 拼签名，`compute_mdhash_id(signature, "doc-")` → `doc-<md5>`（`processor.py:458-495`），随解析结果返回（`raganything_routes.py:333-334, 814`） | 无 `file_source`，只有文件名 `source_name` |
| 上传 `POST /raganything/upload` | `process_document_complete` 未传 `doc_id` → 回退同一套内容哈希（`processor.py:2049-2051`） | 退化为清洗后的文件名 `file_name`（`processor.py:2024`；核心默认 `unknown_source`，`lightrag.py:1396`） |
| 入库 `POST /raganything/ingest` | 调用方传入的业务主键 `request.doc_id`（`raganything_routes.py:133-135`），非内容哈希 | 调用方传入的溯源来源 `request.file_source`（`:136-138`），引用/查重/删除都靠它 |

- **内容哈希 doc_id（解析 / 上传）**：同内容同 id、内容一改就变，天然能做内容级去重，但**不能当业务主键**（审核编辑后 id 会漂移）；路由明确要求入库用业务 id（`raganything_routes.py:848-850`）。
- **业务 doc_id（入库）**：由第三方（Langflow）给（如图号+版本），稳定，可承载版本与覆盖。
- **content_hash 复用**：§4.3.4 缺口里"跨 doc_id 内容去重"所需的 `content_hash`，无需另造——直接复用 `_generate_content_based_doc_id`（`processor.py:458`）生成即可。职责分工：业务 id 管版本/覆盖，content_hash 管"换了 id 但内容没变"的重复。

#### 4.3.3 现状能力（已具备，可直接复用）

- **双路查重 + append/replace 语义**：按 `doc_id` 与 `file_source` 各查一次，append 命中即返回 `duplicated` 跳过，replace 则先删后入（`raganything_routes.py:862-889`）。
- **核心二级去重**：doc_id 已存在→写 `dup-` 记录并跳过（`lightrag.py:1458-1506`）；未传 id 时按内容 hash 生成 doc 主键去重（`lightrag.py:1430`）。
- **覆盖 = 级联删重建**：`adelete_by_doc_id` 同步删 chunks、图元素、doc_status，带管线并发控制（`lightrag.py:3194`）。

#### 4.3.4 缺口与补齐策略

| 缺口 | 现状 | 补齐策略 |
|---|---|---|
| 跨 doc_id 内容去重 | 传业务 id 后仅按 id 去重，同内容不同 id 会重复入库 | 请求体加 `content_hash`，入库前比对；命中 → skip 或转 update |
| 增量粒度 | replace 为整篇删重建，非块级 delta | 默认整篇覆盖；BOM/大文档可选小节级 diff（二期，可基于 §5 `section_path`） |
| 版本治理 | 无版本概念，same id 即视为同一文 | 引入 `doc_version`/`effective_date`：只留有效版 或 多版并存+生效标记 |
| 并发幂等 | background task 的双路查重与删除之间存在竞态窗口 | 同一 `doc_id` 入库复用 workspace 管线锁，防重复块 |
| 删除同步 | 无独立 delete 意图，靠 replace 触发 | ingest 增 `intent=delete`（或复用 DELETE 接口）→ `adelete_by_doc_id` 一致删除 |

> `content_hash`、`intent` 为拟新增入参（现状请求仅 `doc_id`/`file_source`/`mode`，见 §4.2.4）。

#### 4.3.5 幂等判定流程

1. 入参：`doc_id` + `file_source` + `content_hash` + `intent` + `mode`。
2. `intent=delete` → `adelete_by_doc_id` → 三库一致删除。
3. 非删除：查 `doc_id` 是否存在；不存在 → 再查 `file_source` 是否命中同一文件 → 新建入库。
4. 存在：`content_hash` 相同 → **skip**（返回 `duplicated`，幂等）；不同 → **replace**（`adelete_by_doc_id` 后重建）。
5. 全流程在同一 workspace 管线锁内执行，append 不产生重复块。

> Langflow 的预去重只是"省流量的优化"，**最终以 RAGAnything 的判定为准**（单一权威，避免两侧判断不一致）。

### 4.4 Langflow 侧实现规范（doc_id / content_hash）

第三方（Langflow）跳过解析、直接调 `/raganything/ingest` 时，需要自己产出 `doc_id`（业务规则）与 `content_hash`（内容 md5）并随请求下发。二者职责不同：`doc_id` 求"稳"（承载版本/覆盖），`content_hash` 求"准"（判断内容变没变）。

#### 4.4.1 doc_id：业务主键（定规则，非算哈希）

原则：同一份文档每次入库必须得到同一个 `doc_id`；`doc_id` 只保留安全字符 `[A-Za-z0-9_-]`（避免空格/斜杠/中文标点破坏存储键）。

```python
def make_doc_id(source_company: str, doc_type: str, biz_no: str, version: str) -> str:
    raw = f"{source_company}|{doc_type}|{biz_no}|{version}"   # biz_no 如图号/PDM 对象 ID
    return "".join(ch if (ch.isalnum() or ch in "_-") else "_" for ch in raw)
    # 例：A公司_SPEC_FC-X1_1-3
```

- `file_source` 同理由第三方给：稳定的路径或 URI（如 `A公司/规格书/风扇车X1.pdf`），用于引用溯源与按来源查重。
- **禁忌**：时间戳、随机 uuid、自增序号、临时文件路径都不能当 `doc_id`（每次都变 → 无法覆盖）；**尤其不能用 `md5(内容)` 当 `doc_id`**——内容一改 id 就变，等于放弃"同文档覆盖"，退化为只增不改。内容指纹请放到 `content_hash`。

#### 4.4.2 content_hash：内容指纹（自包含 md5）

`compute_mdhash_id` 本质是"前缀 + md5"，第三方不依赖 LightRAG 也能算；对内容签名取 md5 即可（`lightrag/utils.py:530-557`）：

```python
import hashlib
import json


def md5_hex(s: str) -> str:
    # 与 lightrag.utils.compute_args_hash 一致：UTF-8，非法字符替换兜底
    try:
        b = s.encode("utf-8")
    except UnicodeEncodeError:
        b = s.encode("utf-8", errors="replace")
    return hashlib.md5(b).hexdigest()


def content_hash_from_list(content_list) -> str:
    parts = []
    for it in content_list:
        t = it.get("type")
        if t == "text" and it.get("text"):
            parts.append(it["text"].strip())
        elif t == "image" and it.get("img_path"):
            parts.append(f"image:{it['img_path']}")
        elif t == "table" and it.get("table_body"):
            parts.append(f"table:{it['table_body']}")
        elif t == "equation" and it.get("text"):
            parts.append(f"equation:{it['text']}")
        else:
            # 未知块用稳定序列化，避免键顺序影响指纹
            parts.append(json.dumps(it, ensure_ascii=False, sort_keys=True))
    return md5_hex("\n".join(parts))            # 32 位十六进制


def content_hash_from_markdown(md: str) -> str:
    return md5_hex(md)                          # 对实际发送的 markdown 取 md5
```

要点：

- **标准化**：text 先 `strip()`；不同块用 `table:`/`image:`/`equation:` 前缀区分，防类型撞车；片段用 `\n` 连接。
- **敏感字段**：只纳入参与签名的字段，`page_idx`、`table_caption`、`img_caption` 不纳入——改页码/图注但正文不变时指纹不变；**块顺序变化会导致指纹变化**。
- **与 RAGAnything 对齐**：标准块类型（text/table/image/equation）可逐字节一致；未知块 RAGAnything 用 `str(item)`（依赖键顺序、脆弱），若要强对齐就别依赖未知块，或两边统一改用 `json.dumps(sort_keys=True)`。
- **建议**：以 Langflow 为指纹唯一权威（自己算、随请求传，程序只存/比），避免两侧算法不一致。

#### 4.4.3 下发 ingest 的 payload

```jsonc
{
  "doc_id": "A公司_SPEC_FC-X1_1-3",
  "file_source": "A公司/规格书/风扇车X1.pdf",
  "mode": "replace",
  "intent": "update",                                   // 拟扩展
  "content_hash": "42bbc95c39fc2f07d947600f3a5614de",   // 拟扩展
  "metadata": {                                          // 拟扩展
    "source_company": "A公司",
    "doc_type": "spec",
    "doc_version": "1.3"
  },
  "markdown": "# 风扇车 X1 技术规格书\n\n## 1. 概述\n..."   // 或 content_list，二选一
}
```

> `content_hash`、`metadata`、`intent` 为**拟扩展字段**：现状请求模型 `RAGAnythingIngestRequest` 是 `extra="forbid"`，只接受 `doc_id`/`file_source`/`mode` + 内容二选一（`raganything_routes.py:124-143`）。**程序侧需先加这几个字段**，第三方才能发送，否则会 422。

#### 4.4.4 三种场景组合

| 场景 | doc_id | content_hash / mode / intent | 程序动作 |
|---|---|---|---|
| 重跑同文档 | 不变 | hash 不变 | skip（幂等，不重复入库） |
| 内容更新 | 不变 | hash 变 + `mode=replace` | `adelete_by_doc_id` 后重建 |
| 删除 | 指定 | `intent=delete` | 三库一致删除 |

> `doc_id` 求"稳"、`content_hash` 求"准"；两者随请求下发，最终判定以 RAGAnything 为准（呼应 §4.3）。

---

## 5. 分块方案（核心章节）

### 5.1 设计目标与原则

- **边界感知**：在标题、段落、句子、表格边界切分，不再"半句成块"。
- **精度与上下文兼得**：用小 chunk 提升检索精度，用大 chunk 提升 LLM 理解质量。
- **结构可溯源**：每块带 `doc_id + section_path（面包屑）+ page + source_company`。
- **可配置**：分块策略按内容类型配置（chunk policy），不再全局单一 1200/100。
- **不侵入内核**：通过 LightRAG 已有 `chunking_func` 钩子（`lightrag/lightrag.py:332-365`）注入，保底可回退到 `chunking_by_token_size`。

### 5.2 四步分块流水线

![图3 四步分块流水线](diagrams/03-chunking-pipeline.png)

> 图3：四步分块流水线

1. **文档树构建**：用 LlamaIndex `MarkdownNodeParser` 按标题层级解析为节点树，`section_path` 记录如 `概述/技术参数/尺寸`。
2. **结构感知切分**：优先在标题/空行（段落）/句末/表格边界切；单段落超预算才按句子递归切分；表格整体保留。
3. **父子分块（small-to-big）**：
   - **child**（约 200-400 token）：进入 `chunks_vdb` 用于精确检索；
   - **parent**（约 1000-2000 token，即小节整体）：检索命中 child 后自动上卷到 parent 喂给 LLM。
   - 价值：检索更准（小块聚焦）、回答更稳（大块完整上下文减少碎片误推），同时抑制幻觉。
4. **上下文头注入（contextual retrieval）**：向量化前给 child 加前缀 `【文档标题｜小节面包屑｜来源公司】`，显著提升跨文档命中精度。

**父子分块（small-to-big）示意：**

![图4 父子分块 small-to-big 示意](diagrams/04-parent-child.png)

> 图4：父子分块 small-to-big 示意

**两种切块对比：**

| 维度 | 普通定长切块 | 父子分块（small-to-big） |
|---|---|---|
| 检索精度 | 块大而杂，命中噪声多 | child 小而精，命中更准 |
| 上下文完整度 | 易切断，LLM 只见碎片 | 上卷 parent，LLM 见完整小节 |
| 溯源粒度 | 粗（仅文件） | 细（小节/面包屑） |
| 幻觉倾向 | 高（碎片误推） | 低（完整上下文约束） |

### 5.3 内容类型专用矩阵（chunk policy）

| 内容类型 | 分块策略 | child/parent 尺寸 | 备注 |
|---|---|---|---|
| 散文 / Markdown 正文 | 标题→段落→句子递归切分，句子级重叠 | 300 / 1500 | 默认 |
| 表格（尤其 BOM） | **不切**，整表保留 + 结构化解析（§8） | 整表 | 数值保真 |
| 列表（BOM 行 / 规格） | 按条目感知切分 | 按行预算 | 保持每行完整 |
| 多模态（图/公式） | 沿用 RAGAnything 模板块，按类型独立预算 | 400-600 | 图片降采样/数量限制沿用现有 VLM 预算 |

**分块决策流程：**

![图5 分块决策流程](diagrams/05-chunk-decision.png)

> 图5：分块决策流程

### 5.4 chunk 主键修正

- 由 `chunk-<MD5(content)>` 改为 **`doc_id + section_path + order`** 组合键。
- 解决：①跨文档相同内容串行；②`full_doc_id` 被覆盖；③溯源污染。
- 保留内容 hash 作为去重辅助字段，但不再作主键。

### 5.5 与现有代码的衔接

- 通过 `chunking_func`（`lightrag/lightrag.py:332-365`）注入新分块器，输出仍为 LightRAG 标准 chunk 结构（`content/tokens/chunk_order_index/...`），**下游抽取/入库链路无需大改**。
- 多候选实现：LlamaIndex `MarkdownNodeParser` + `HierarchicalNodeParser` + `SentenceSplitter` 组合；辅以自定义 glue 生成父子关系与上下文头。

---

## 6. 来源（公司）过滤方案（需求②）

### 6.1 一条维度端到端贯通

`source_company`（单值）+ `source_tags`（多值集合）贯穿：**写入 → 存储 → 检索**。

![图6 来源过滤端到端贯通](diagrams/06-source-filter-flow.png)

> 图6：来源过滤端到端贯通

### 6.2 各层改造要点

- **写入**：metadata 进入 `doc_status.metadata`、chunk 记录、实体/关系属性。
- **Milvus**：三类 collection 各加 `source_company VARCHAR` 字段 + **INVERTED 标量索引**；`query()` 增 `filter` 形参透传给 `client.search(..., filter=expr)`（`:1494-1538`）。
- **Neo4j**：节点/边加 `source_company` 属性（多值用列表）；相关 Cypher 加 `WHERE`。
- **检索编排**：`QueryParam` 增 `source_filter / product_filter / doc_type_filter / doc_version`；沿 `kg_query → _build_query_context → _perform_kg_search → _get_vector_context / _get_node_data / _get_edge_data` 一路透传；`naive_query` 同步支持。
- **多来源实体**：一个实体出现在多家公司文档中，用集合 `source_tags` 完整保留，Milvus 用 ARRAY 字段做包含过滤。

### 6.3 过滤语义与边界

- **白名单过滤**：query 可限定"只在这几家公司/产品/版本内检索"。
- **多租户**：结合现有 workspace 隔离，做"库级 + 来源级"双层控制。
- **注意**：当前 `source_id`/`file_path` 在实体/关系上被截断（300/100），**后过滤（靠 chunk 反查实体归属）有损**；因此必须在节点/边上直接落 `source_company` 集合属性，而非事后推断。

---

## 7. 知识图谱与本体语义增强（含"Fuseki 放哪"结论）

### 7.1 知识图谱增强

- **本体约束抽取**：用工业本体 TBox 的类/关系词表替换通用 `ENTITY_TYPES`（`constants.py:29-41`），经 `addon_params`（`lightrag.py:510-516`）注入抽取 prompt（`prompt.py`，选择逻辑 `operate.py:2882-2891`）。例：`Component / Assembly / Material / Process / Document / Supplier / Specification`，关系 `hasPart / requiresMaterial / producedBy / conformsTo`。
- **抽取后归一化 / 对齐**：LLM 抽出的自由类型/关系映射到规范本体类与属性（"零件/部件/component" → `:Component`），提升跨文档一致性。
- **实体消歧**：在精确同名之上加规则 + 向量相似度合并（工业料号、别名、中英混写）。
- **社区报告（可选）**：新增 Leiden 社区检测 + LLM 社区摘要，改善"全局主题类"问答（当前无，成本较高，列可选阶段）。
- 复用 `insert_custom_kg`（`lightrag.py:2391-2566`）落盘归一化三元组 / BOM 结构。

### 7.2 本体（Fuseki）放在哪个环节 —— 明确结论

> **结论：本体以"数据接入 → 抽取归一化"环节为主落点；Fuseki 作为 BOM/PDM 结构化路径的 RDF 存储 + 推理 + SPARQL 层为辅；查询期再用本体做语义扩展。本体不应侵入纯 token 切分环节。**

**三落点一览：**

| 落点 | 角色 | 做什么 | 为什么 |
|---|---|---|---|
| 接入 / 抽取归一化 | **主** | 约束抽取类型、对齐校验归一化 | 收益最大、成本最低，不依赖独立存储 |
| Fuseki 结构化层 | 辅 | RDF 物化 + OWL 推理 + SPARQL | 标准化 + 推理 + 精确查询，向量库替代不了 |
| 查询期语义扩展 | 辅 | 同义/层级扩展查询 | 提升召回，与向量检索混合 |

三处触点：

1. **主落点：接入/知识建模环节（ingestion + extraction normalization）**
   - 预先定义领域本体（TBox：工业类与关系词表）；
   - 用它 (a) 约束抽取 prompt 的实体类型/关系类型；(b) 对抽出的三元组做**对齐/校验/归一化**后再入库。
   - 为什么放这里：**收益最大、成本最低**，且不依赖引入独立存储；直接决定图谱质量与跨文档一致性。
2. **辅落点：Fuseki 作为结构化路径的 RDF/推理/SPARQL 层**
   - 把 BOM/产品/物料等规范三元组物化进 Fuseki；
   - 跑 OWL/RDFS 推理（如 `hasPart` 传递闭包推导"包含关系"）；
   - 对外提供 **SPARQL** 精确结构化查询。
   - 为什么是 Fuseki：这正是"再加一个向量库"无法替代的能力（标准化 + 推理 + 精确查询）。
3. **辅落点：查询期语义扩展**
   - 用本体同义/层级（`subClassOf`/同义词）对 query 做扩展/路由，提升召回，与向量检索混合。

![图7 本体三落点](diagrams/07-ontology-placement.png)

> 图7：本体三落点

### 7.3 一句话总结

本体放在"**数据进来、喂给大模型抽取之后、落库之前**"这一环做归一化最划算；Fuseki 专管 **BOM 这类结构化数据的推理与精确查询**，不当普通文本库用。

---

## 8. BOM 与工业软件结构化路径（重点章节）

### 8.1 核心原则

**结构化数据不走文本分块，走原生图 + RDF。** BOM 是天然的层级图（产品 → 总成 → 子总成 → 零件，带数量、版本、位号）。把 BOM 当文本切块必然丢失层级与数值精度，工业场景不可接受。

### 8.2 Neo4j 原生 BOM 图

![图8 BOM 层级图](diagrams/08-bom-graph.png)

> 图8：BOM 层级图

- 数量/版本/位号**来自结构化字段，不被 LLM 改写**。
- 可通过图查询回答"某产品下所有零件及数量""某零件的父级总成"等。

### 8.3 Fuseki（RDF/OWL）结构化层

- 物化规范三元组到命名图（按 `source/product` 切分）。
- OWL 推理推导隐含关系（如传递的"包含"关系、子类归属）。
- 对外 SPARQL 端点，承接**确定性**结构化问答。

### 8.4 数值可信：确定性查询优先

- BOM 数量/层级类问题由 **SPARQL / 图查询**给出**确定性答案**，LLM 只负责组织语言、不生成数字。
- 这是工业场景"**杜绝幻觉、可信**"的核心手段：能查的不生成，能算的不猜。

### 8.5 工业软件对接

- PDM/PLM/Solidworks/DelmiaWorks 经中间层（或 Langflow）导出**结构化 BOM/属性数据**，走本节图/RDF 通道：JSON → `POST /raganything/ingest`（`bom` 分支）→ `insert_custom_kg`（`lightrag.py` 的 `ainsert_custom_kg`）→ Neo4j 原生图（+ Fuseki RDF）。
- 文本类（图纸说明、工艺手册）走 §5 分块路径；结构化类（BOM、参数表）走本节图/RDF 路径——**双路并行，各得其所**。

**接入方式**

- 端点：`POST /raganything/ingest`（配置 API Key 时需鉴权），payload 三选一：`content_list` / `markdown` / `bom`。
- 业务主键：`doc_id`（业务唯一，如 `图号_版本`）+ `file_source`（引用溯源）。
- `mode`：`append`（已存在则跳过）/ `replace`（先删后写）。
- 响应：`{ status: success | duplicated | failure, message, track_id, doc_id }`；入库后台执行，`track_id` 用于追踪。

**三种请求体对照（三选一；`doc_id` / `file_source` / `mode` 三者相同）：**

| payload | 传什么 | 处理链路 | 适用场景 | 数值 / 确定性 |
|---|---|---|---|---|
| `markdown` | 一整篇 Markdown 正文（字符串） | `insert_text_content` → `LightRAG.ainsert` → 按 token 切块 → LLM 抽取实体/关系 | 图纸说明 / 工艺手册等纯文本 | LLM 依上下文抽取，数值不保证 |
| `content_list` | 带类型多模态块数组（`text`/`table`/`image`/`equation` + `page_idx`） | `insert_content_list` → RAGAnything 多模态 → LLM 抽取 | 含图 / 表 / 公式 / 复杂版面 | 表格保留结构，数值仍需抽取 |
| `bom` | 结构化 BOM 树（`nodes`/`edges`/`metadata`） | `insert_custom_kg` → 原生图，`qty/rev/position` 为图边属性 | BOM / 参数表等结构化数据 | 结构化字段，Cypher/SPARQL 确定性查询 |

`markdown` 分支：

```jsonc
{ "doc_id": "A公司_SPEC_FC-X1_1-3", "file_source": "A公司/规格书/风扇车X1.pdf", "mode": "append",
  "markdown": "# 风扇车 X1 技术规格书\n\n## 1. 概述\n..." }
```

`content_list` 分支：

```jsonc
{ "doc_id": "A公司_SPEC_FC-X1_1-3", "file_source": "A公司/规格书/风扇车X1.pdf", "mode": "append",
  "content_list": [
    {"type": "text",  "text": "1. 概述\n风扇车 X1 用于……", "page_idx": 0},
    {"type": "table", "table_body": "<table>...</table>", "table_caption": ["表2 技术参数"], "page_idx": 1},
    {"type": "image", "img_path": "images/fig1.png",   "img_caption": ["图1 总装图"],   "page_idx": 2}
  ] }
```

`bom` 分支：

```jsonc
{
  "doc_id": "PDM-BOM-FC-X1-1.3",
  "file_source": "PDM/风扇车X1/BOM.csv",
  "mode": "append",              // append（已存在则跳过）| replace（先删后写）
  "bom": {
    "root": "风扇车-X1",
    "metadata": { "source_company": "A公司", "product_model": "风扇车-X1", "doc_version": "1.3" },
    "nodes": [
      { "id": "FAN-001",    "name": "叶轮总成", "type": "Assembly", "attrs": { "material": "不锈钢" } },
      { "id": "FAN-001-01", "name": "叶片",     "type": "Part",     "attrs": { "material": "铝合金" } }
    ],
    "edges": [
      { "parent": "风扇车-X1", "child": "FAN-001",    "relation": "HAS_ASSEMBLY", "qty": 1, "rev": "A" },
      { "parent": "FAN-001",   "child": "FAN-001-01", "relation": "HAS_PART",     "qty": 8, "rev": "A", "position": "1" }
    ]
  }
}
```

**字段映射（→ `insert_custom_kg`）：**

| JSON 字段 | 写入 | 说明 |
|---|---|---|
| `bom.nodes[]` | `entities[]` | `entity_name`=id，`entity_type`=type，`description`=name+attrs；attrs 与 metadata 标量透传为节点属性 |
| `bom.edges[]` | `relationships[]` | `src_id`=parent，`tgt_id`=child，`description`/`keywords`=relation，`weight`=qty；`qty/rev/position` 透传为图边属性 |
| 每节点 | `chunks[]` | `content`=节点描述，`source_id`=节点 id（每块唯一），`file_path`=file_source，`full_doc_id`=doc_id 保溯源 |
| `metadata` | 节点属性 | `source_company`/`product_model`/`doc_version` 等，供 §6 过滤 |

**行为与约束**

- **查重 / 覆盖**：`append` 命中 `doc_id` 或 `file_source` → 返回 `duplicated`；`replace` 先 `adelete_by_doc_id` 再写。入库同时登记 `doc_status` / `full_entities` / `full_relations`，保证覆盖与级联删除生效。
- **确定性**：`qty/rev/position` 为图边真实属性，BOM 数值由 Cypher/SPARQL 直接给出，LLM 不生成数字（呼应 §8.4）。
- **节点 id 唯一性**：`entity_name` 取节点 `id`，图上按 id 合并；跨产品同 id 会并为一个节点，需用产品型号前缀（如 `风扇车-X1/FAN-001`）或 PDM 全局 GUID。

**双路对照：**

| 数据类型 | 处理路径 | 数值来源 | 可信性 |
|---|---|---|---|
| 图纸说明 / 工艺手册 / 规格散文 | §5 文本分块 + 向量检索 | LLM 依上下文组织 | 依赖检索质量 + 引用溯源 |
| BOM / 参数表 / 层级结构 | Neo4j 原生图 + Fuseki SPARQL | 结构化字段，确定性查询 | **100% 可验证，无幻觉空间** |

**双路并行示意：**

![图9 文本/结构化双路并行](diagrams/09-dual-path.png)

> 图9：文本/结构化双路并行

---

## 9. 反幻觉 / 可信 / 可溯源 / 答案质量机制（需求③）

| 机制 | 做法 | 代码落点/依据 |
|---|---|---|
| **溯源到小节级** | 修复 `full_doc_id` 丢弃，chunk 携带 `doc_id + source_company + section_path + page`；引用升级到小节级 | `operate.py:3474-3528, 3912-4011`；`utils.py:3131-3252, 3255-3318` |
| **父子上下文** | LLM 拿到完整小节（parent），减少碎片误推 | §5.2 |
| **强制引用 + 弃答** | prompt 要求"仅据上下文作答 + 标注 `[ref]`"；rerank + `min_rerank_score` 阈值，低置信度**弃答** | `utils.py:2579-2729` |
| **结构化事实走确定性查询** | BOM/数值由图/SPARQL 给答案；可选 groundedness 校验 | §8.4 |
| **可控过滤** | 来源/产品/版本/类型检索过滤 + 多租户 allow-list | §6 |

**防幻觉三道闸：**

![图10 防幻觉三道闸](diagrams/10-guardrails.png)

> 图10：防幻觉三道闸

关键：**让"可信"可被审计**——每条答案都能点回"哪份文档、哪一节、哪家公司"；数值题直接来自结构化查询，天然无幻觉空间。

---

## 10. 技术选型（可选方案与最终选择理由）

### 10.1 选型原则

- **复用现有资产优先**：已有 LightRAG / Milvus / Neo4j 生态能改则不换，降低迁移与重嵌入成本。
- **私有化 / 离线优先**：数据不出内网，模型与推理尽量本地化。
- **可落地与成本**：优先开源、社区成熟、运维成本低的方案。
- **可演进**：保留替换口子（如过滤需求极重时从 Milvus 评估 Qdrant）。
- **组件级引入而非推翻重来**：例如 LlamaIndex 只补"分块/索引"组件，不整体替换 LightRAG。

### 10.2 候选方案总表

| 维度 | 可选方案 | 最终选择 |
|---|---|---|
| RAG 编排框架 | LightRAG / LlamaIndex（全量）/ LangChain / 自研 | **LightRAG 为主 + LlamaIndex 组件级** |
| 分块框架/策略 | LightRAG 原生 token 切 / LlamaIndex NodeParser / 自研结构感知 / unstructured | **LlamaIndex NodeParser + 自定义 glue** |
| 向量数据库 | Milvus / Qdrant / pgvector / Faiss / Chroma | **Milvus（沿用）** |
| 图数据库 / 知识图谱 | Neo4j / NebulaGraph / ArangoDB / NetworkX | **Neo4j（沿用）** |
| 本体存储与推理 | Fuseki(Jena) / Neo4j 原生(neosemantics/APOC) / RDFLib / GraphDB / Stardog | **Fuseki** |
| 嵌入模型 | BGE-M3 / bge-large-zh / multilingual-e5 / text-embedding-3-large / Jina embeddings | **BGE-M3** |
| 重排模型 | bge-reranker-v2-m3 / bce-reranker / Cohere rerank / Jina reranker / 不启用 | **bge-reranker-v2-m3** |
| LLM 本地推理 | Ollama / vLLM / llama.cpp / TGI / 云 API | **Ollama（规模化可上 vLLM）** |
| 文档解析 / 多模态 | Langflow / MinerU / Docling / PaddleOCR / Unstructured | **Langflow 为主 + RAGAnything 内置解析兜底** |
| 结构化 BOM | 文本切块 / 关系型表 / 属性图(Neo4j) / RDF(Fuseki) | **属性图 + RDF/SPARQL** |

### 10.3 最终选择理由（含为何放弃其它候选）

| 维度 | 最终选择理由 |
|---|---|
| RAG 编排框架 | LightRAG 已具备 KG 抽取 + 多模式检索 + 可插拔存储，重写成本高；LlamaIndex 仅作分块/索引组件补强，不整体替换，保留已有 KG 与存储资产。相较 LangChain，LightRAG 的图谱能力更贴合本需求。 |
| 分块框架/策略 | LlamaIndex `MarkdownNodeParser + HierarchicalNodeParser + SentenceSplitter` 现成具备结构感知与父子（small-to-big）分块；`unstructured` 偏文档解析、无检索级父子语义；纯自研重复造轮子、长期维护成本高。 |
| 向量数据库 | Milvus 已在线运行，新增标量字段 + INVERTED 索引即可实现来源过滤，改造与迁移成本最低，且可平滑扩到亿级。Qdrant 原生 payload 过滤更强但需数据迁移，列为备选；pgvector/Chroma/Faiss 在规模、多租户或过滤能力上不足。 |
| 图数据库/知识图谱 | Neo4j 已有属性图、workspace 隔离、CJK 全文索引，生态成熟且可通过 neosemantics 接入 RDF。NebulaGraph 超大规模更强但迁移与改造大；NetworkX 仅适合本地开发，不适合生产。 |
| 本体存储与推理 | Fuseki（Jena）标准支持 RDF/SPARQL + OWL/RDFS 推理、开源免费、开箱即用；Neo4j 原生缺 OWL 推理能力；RDFLib 适合嵌入式小规模、难承担在线高并发查询；GraphDB/Stardog 商业授权成本高。 |
| 嵌入模型 | BGE-M3 中英多语、支持长文本（8192）、可本地部署，社区与配套成熟；text-embedding-3-large 需上云、与私有化冲突；bge-large-zh 偏纯中文且长文本弱；multilingual-e5 / Jina 可作备选。 |
| 重排模型 | bge-reranker-v2-m3 与 BGE-M3 同源、多语、本地可部署、效果稳定，且文档强调"mix + rerank"对质量关键；Cohere/Jina 需联网或授权；不启用重排会明显损检索质量。 |
| LLM 本地推理 | Ollama 部署简单、模型管理方便，契合私有化离线；vLLM 吞吐/并发更强但运维更重，作为规模化阶段的进阶选项；云 API 违反"数据不出内网"，仅在复杂抽取可分级调用。 |
| 文档解析/多模态 | 尊重现状：以 Langflow 作为主解析入口（第三方多模态解析），RAGAnything 已内置 MinerU/Docling/PaddleOCR 可切换兜底（`RAGANYTHING_PARSER`），按文档类型择优。 |
| 结构化 BOM | BOM 天然层级图，用属性图（Neo4j）便于图查询、用 RDF（Fuseki）支持推理与精确 SPARQL；文本切块必然丢失层级与数值精度，关系型表难以承载松散多变的 BOM 结构。 |

---

### 10.4 NebulaGraph 和 Neo4j 对比

**结论先行：** 工业私有知识库优先选 **NebulaGraph 社区版**（国产可控、分布式能力免费）；若只是快速做原型、且团队熟悉 Cypher，选 **Neo4j 社区版单节点**。

**维度对比**

| 对比维度 | 优先级 | NebulaGraph | Neo4j | 对本场景的影响 |
| --- | :-: | --- | --- | --- |
| 架构定位 | ★★★★★ | 原生分布式（计算/存储分离，GraphD/StorageD/MetaD 三组件），可横向扩展 | 单机优先（社区版仅单节点，企业版才支持集群），单节点性能极致 | 多工厂/多业务线（亿级节点）→ NebulaGraph；单企业内部（千万级节点）→ Neo4j 单节点足够 |
| 合规/国产化 | ★★★★★ | 国产开源（PingCAP 系团队），自主可控、无海外风险，适配国产 CPU/OS | 美国公司（Neo4j Inc.），企业版存在合规审查风险，社区版无集群能力 | 国企/军工/涉密场景→必须 NebulaGraph；无合规要求→看团队熟悉度 |
| 性能与规模 | ★★★★☆ | 十亿级节点/边稳定，跨分片查询需优化；单节点性能略弱于 Neo4j | 千万~亿级节点低延迟点查/小范围遍历性能拉满；集群版成本极高 | 初期百万~千万级→ Neo4j 单节点足够；未来扩到十亿级→ NebulaGraph |
| LightRAG 兼容性 | ★★★★☆ | 官方适配（`lightrag/storage/nebula_impl.py`），支持分布式写入/查询与图+向量混合检索 | 官方适配（`lightrag/storage/neo4j_impl.py`），单节点适配完美，集群版需微调 | 两者均可直接使用，无需魔改 LightRAG |
| 查询语言与生态 | ★★★☆☆ | nGQL（类 Cypher，语法有差异，学习成本约 1-2 周），国内社区活跃、海外生态弱 | Cypher（图查询事实标准，生态完善：GDS 图算法、可视化工具齐全），全球社区活跃 | 团队无图数据库经验→ Neo4j 上手更快；有分布式运维经验→ NebulaGraph 无压力 |
| 运维成本 | ★★★☆☆ | 组件较多（三类服务 + 可选扩容节点），需分布式运维能力；官方提供 Console 管理工具 | 单节点零门槛（Docker 一键起）；集群运维复杂但有官方支持 | 仅单节点运维经验→ Neo4j；有分布式基础→ NebulaGraph |
| 成本 | ★★★☆☆ | 社区版全功能开源免费（含分布式），企业版按需收费（较 Neo4j 低 30%-50%） | 社区版无集群/高级索引，企业版集群授权费极高（单节点年付约 20w+） | 预算有限→ NebulaGraph 社区版；预算充足且要快速落地→ Neo4j 企业版集群 |
| 向量支持 | ★★☆☆☆ | 3.x 起支持向量属性，但图+向量混合检索仍由 LightRAG 实现 | 社区版无向量索引，企业版有；混合检索由 LightRAG 实现 | 本方案向量检索走 Milvus，图库只存结构化实体/关系→ 两者均满足 |

**快速决策树：**

![图12 图数据库选型决策树](diagrams/12-graph-db-decision.png)

> 图12：图数据库选型决策树（Q1 合规 → Q2 规模 → Q3 团队经验）

**一句话结论：** 工业私有知识库优先 NebulaGraph 社区版；仅原型验证或团队只会 Cypher 时选 Neo4j 社区版单节点。

## 11. 数据模型与 Schema

### 11.1 Chunk 记录（逻辑模型）

| 字段 | 说明 |
|---|---|
| `chunk_id` | `doc_id + section_path + order`（修正主键） |
| `content` | 原文片段 |
| `embed_content` | 上下文头 + content（实际向量化的文本） |
| `tokens` / `chunk_order_index` | 长度 / 顺序 |
| `parent_chunk_id` | 上卷父块（small-to-big） |
| `section_path` | 面包屑，如 `概述/技术参数/尺寸` |
| `page` | 页码（若有） |
| `full_doc_id` / `file_path` | 文档级溯源 |
| `source_company` / `source_tags` | 来源公司（多值） |
| `doc_type` / `doc_version` / `product_model` | 业务维度 |

### 11.2 Milvus Schema（增量）

| collection | 新增字段 | 新增索引 |
|---|---|---|
| `entities` | `source_company`、`entity_type` | `source_company` INVERTED |
| `relationships` | `source_company` | `source_company` INVERTED |
| `chunks` | `source_company`、`doc_type`、`section_path`、`parent_chunk_id` | `source_company`、`doc_type` INVERTED |

- 保留现有 `entity_name/src_id/tgt_id/full_doc_id` 索引。
- `query()` 增加 `filter` 形参，透传 `client.search(filter=expr)`。

### 11.3 Neo4j（增量）

| 项 | 说明 |
|---|---|
| 节点/边属性 | 新增 `source_company`（多值列表） |
| BOM 关系 | `(:Product)-[:HAS_ASSEMBLY {qty,rev}]->(:Assembly)-[:HAS_PART {qty,rev,position}]->(:Part)` |
| 本体标签 | 本体类作为节点标签（如 `:Component`） |

### 11.4 Fuseki

| 项 | 说明 |
|---|---|
| 命名图 | 按 `source/product` 切分 |
| 本体/实例 | `TBox`（本体 schema）+ 物化 `ABox`（实例三元组） |
| 查询端点 | SPARQL 端点承接结构化查询与推理 |

### 11.5 QueryParam 扩展

| 字段 | 含义 |
|---|---|
| `source_filter` | 公司列表（白名单） |
| `product_filter` | 产品型号 |
| `doc_type_filter` | 文档类型 |
| `doc_version` | 版本 |

> 以上字段沿 `kg_query → … → vdb.query` 全链路透传。

---

## 12. 分阶段路线图 + 验收指标 + 风险

### 12.1 分阶段路线图

| 阶段 | 内容 | 产出 | 验证 |
|---|---|---|---|
| **0 契约与基线** | 定义接入契约 + 元数据 schema；测量现状基线指标 | 契约文档、基线报告 | 基线可复现 |
| **1 分块重构 POC** | 结构感知 + 父子分块 + 上下文头 + 来源过滤；Neo4j+Milvus 打通 | 某产品线小样本可跑 | 召回/引用/延迟对比基线 |
| **2 KG/本体增强 试点** | 工业本体 TBox + 本体约束抽取/归一化 + 实体消歧 + 来源过滤全链路 | 归一化后的 KG | 实体一致率、来源过滤正确率 |
| **3 BOM/工业软件结构化 试点** | Neo4j 原生 BOM 图 + Fuseki RDF/推理/SPARQL；对接 PDM/PLM 样例 | 结构化问答可跑 | BOM 数值准确率（应 100%） |
| **4 推广与治理** | 全量接入、监控、增量更新、多租户/权限、成本优化 | 生产化系统 | 稳定性/成本达标 |

**路线时间线：**

![图11 分阶段落地路线图](diagrams/11-roadmap-timeline.png)

> 图11：分阶段落地路线图

### 12.2 可量化验收指标

| 维度 | 指标 |
|---|---|
| 检索 | Recall@k、上下文精确率 |
| 溯源 | 引用准确率、可溯源率（每条答案可回指到原文小节） |
| 可信 | 幻觉率（人工评估 + groundedness） |
| 结构化 | BOM 数值准确率（走 SPARQL 应 100%）、来源过滤正确率 |
| 性能 | P95 延迟、索引吞吐 |
| 成本 | 单文档 token 成本 |

### 12.3 风险与缓解

| 风险 | 说明 | 缓解 |
|---|---|---|
| LLM 抽取成本↑ | 父子分块 + 归一化 + 社区摘要增加 token | 分级模型、缓存、本地 Ollama、按需启用社区摘要 |
| 本体建模工作量 | 领域本体一次性投入大 | 先小范围（某产品线）收敛，逐步扩展 |
| 解析质量依赖 Langflow | 上游解析差 → 下游分块再好在差数据上也无解 | 契约化校验、解析质量抽检 |
| 实体消歧误差 | 相似度合并可能误合 | 规则优先 + 阈值可调 + 人工复核样本 |
| 改嵌入需重建索引 | 换嵌入模型维度变，必须重建 | 选型一次到位（BGE-M3），预留重建窗口 |
| 溯源截断 | 实体/关系 source_id/file_path 截断（300/100） | 关键维度直接落属性而非事后拼接 |

---

## 附录 A：代码级改造点（file:line，实施参考）

> 行号基于当前仓库，实施前请核对（代码可能变动）。

| 改造点 | 位置 |
|---|---|
| 分块器注入 / 主键 | `lightrag/lightrag.py:332-365`(chunking_func)、`:1991-1999`(chunk dict 加元数据)、`:1315-1325`(custom chunks)、`:2391-2566`(insert_custom_kg) |
| 分块算法 | `lightrag/operate.py:100-163` |
| 溯源断链修复 | `operate.py:3474-3528`、`:3912-4011`、`:4513-4669`、`:4764-4964`；`lightrag/utils.py:3255-3318`、`:3131-3252` |
| 来源过滤 | `lightrag/kg/milvus_impl.py:407-493`(schema)、`:552-670`(加 INVERTED 索引)、`:1494-1538`(query 加 filter)；`lightrag/base.py:84-169`(QueryParam)、`:261-272`(query 签名)；`lightrag/kg/neo4j_impl.py:1094-1207`(upsert + 属性) |
| 抽取 / 本体 | `lightrag/prompt.py`(抽取 prompt)、`lightrag/constants.py:29-41`(ENTITY_TYPES)、`operate.py:2882-2993`(prompt/gleaning)、`lightrag/lightrag.py:510-516`(entity_types 注入) |
| 接入契约 | `lightrag/api/routers/raganything_routes.py:838-937`(/ingest)、`:431-561`(上传)、`lightrag/api/config.py`(新增配置) |

## 附录 B：接入契约示例（Langflow → RagAnything）

```jsonc
POST /raganything/ingest
{
  "doc_id": "PDM-FAN-2024-0001",
  "metadata": {
    "source_company": "A公司",
    "doc_type": "spec",
    "doc_version": "1.3",
    "product_model": "风扇车-X1",
    "effective_date": "2024-06-01",
    "lang": "zh"
  },
  "markdown": "## 概述\n本产品用于……\n\n## 技术参数\n| 参数 | 数值 |\n|---|---|\n| 转速 | 1200rpm |"
}
```

## 附录 C：术语表

| 术语 | 含义 |
|---|---|
| 分块（chunking） | 将长文档切成检索/生成单元 |
| 父子分块（small-to-big） | 小块检索、大块喂模型 |
| 上下文头（contextual retrieval） | 向量化前给块加标题/面包屑/来源前缀 |
| BOM | 物料清单（Bill of Materials），层级结构 |
| 本体（Ontology） | 领域概念与关系的规范化 schema（TBox） |
| TBox / ABox | 本体定义（类/属性）/ 实例三元组 |
| SPARQL | RDF 查询语言 |
| Fuseki | Apache Jena 的 RDF 三元组库 + SPARQL 端点 |
| 弃答 | 低置信度时拒绝作答而非硬编 |
| 溯源 | 答案可回指到原始文档/小节 |