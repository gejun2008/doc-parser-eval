# 文档智能服务引入新模型评估策略与架构方案报告

> **版本**：v2.0（ParseBench + olmOCR-Bench + OmniDoc-Fin-ZH 三基准融合版）  
> **适用范围**：金融 / 证券 / 保险场景文档解析、OCR 与 VLM（视觉语言模型）引入及替换评估  
> **配套交付物**：
> - 交互式看板原型：[eval_dashboard_demo.html](./eval_dashboard_demo.html)（零依赖，浏览器直接打开交互）
> - 中文金融精选子集清单：[omnidoc_fin_subset.jsonl](../data/omnidoc_fin_subset.jsonl)（180 页，可直接复核并提交至 `doc-parser-eval`）

---

## 1. 执行摘要（Executive Summary）

当面向金融、证券研报、保险单据的文档智能服务引入新的大模型（VLM）或升级混合解析链路（传统 OCR + VLM 路由）时，团队面临三个核心挑战：
1. **基准选型与口径统一**：不同公开集各有侧重——`ParseBench` 聚焦英文企业金融/保险/图表与严重度评分，`olmOCR-Bench` 聚焦通用 OCR 极限单测，二者均缺少**中文金融研报与三线/少线财务表**覆盖；而不同基准的底层评测协议（严重度加权、单元测试 Pass Rate、TEDS/NED）异构，需要统一总分框架支撑横向决策。
2. **SIT 热接入效率**：服务已部署在 SIT，每当新模型 API 或后端适配分支就绪，如何做到**不重启评估平台、不热改主服务代码**即可快速跑测并产出对比报告。
3. **重精度轻工程**：只看离线精度容易忽略延迟、单页成本、长页复读死循环与严重语义错漏（如财报数字错列、删除线失效价格误采）等生产红线。

本方案围绕 **4 大核心维度** 建立标准化评估体系：
1. **数据集、金标与分层评估体系**：确立 **ParseBench + olmOCR-Bench + OmniDoc-Fin-ZH（180 页精选）** 组合与「各集专评、总分统一」双层评分框架。
2. **评估报告与 Dashboard 设计**：L1 全局榜单 → L2 A/B 切片对比 → L3 Badcase 样本下钻 + 自助评测入口。
3. **评测执行引擎与 SIT 动态接入架构**：推理/打分解耦、异步缓存、**以「配置级热注册 + 契约化 SUT Endpoint」替代高风险的代码级热启动**，并与 `doc-parser-eval` 仓库版本联动溯源。
4. **工程指标、准入红线与迭代闭环**：质量-成本-延迟帕累托分析、严重度感知 Quality Gate、Badcase 回流金标飞轮。

---

## 2. 维度一：数据集、金标与分层评估体系

### 2.1 基准选型决策：为什么采用「ParseBench + olmOCR-Bench + OmniDoc-Fin-ZH 精选」？

| 基准集 | 定位与角色 | 核心覆盖内容 | 语言覆盖 | 底层评测方法（已有 GT & Eval） |
| :--- | :--- | :--- | :--- | :--- |
| **ParseBench** | **核心业务主集** | 企业级金融报告、保险单据、政府表单；覆盖复杂表格、**图表数据抽取**、语义格式（删除线/上标/层级）、Visual Grounding | 以**英文**企业文档为主 | 开源 Harness + **Severity-Aware 严重度加权评分**（致命解析错误施加更重惩罚） |
| **olmOCR-Bench** (`olmocr/`) | **基础 OCR 硬实力压测集** | **1,403 页** PDF：`arxiv_math`(522)、`headers_footers`(266)、`multi_column`(231)、`tables`(188)、`old_scans`(98)、`long_tiny_text`(62)、`old_scans_math`(36) | 以**英文**为主 | 7,000+ **确定性单元测试断言**（Pass / Fail Rate） |
| **OmniDoc-Fin-ZH** (`omnidoc_fin_subset.jsonl`) | **中文金融/股市/保险补盲集** | 从工作区 1,651 页 OmniDocBench 中剔除 ~1,470 页试卷/教材/笔记等冗余页，**精选 180 页**中文金融样本（研报 122、财经报刊 42、书籍 10、PPT 6）；覆盖财报宏观(164)、股市证券(120)、保险(36) | **简中 177 + 繁中 3**（专补前两集中文盲区） | 文本 `1 - NED`、表格 `TEDS`（聚焦横线表 91 / 少线表 49 / 跨行合并表 `table_span` 32 / 全线表 23 / 省略线表 18）、阅读序 |
| **Private Business Gold** | **上线一票否决回归集** | 脱敏真实业务单据（保单条款、投研报告、历史线上 Badcase），版本化演进（如 `biz_gold_v1.2`） | 按实际业务分布 | 关键字段 Exact Match / Token F1 + 固定版本 LLM-as-a-Judge |

> **为什么不跑全量 OmniDocBench？**  
> `ParseBench` 已高质量覆盖企业金融/保险语义与图表，`olmOCR-Bench` 已覆盖通用版面/公式/老旧扫描压测，全量 OmniDocBench 中近 90% 的教材、试卷、笔记样本与前两者高度冗余。仅抽取 **180 页中文金融/股市/保险精选子集**，即可用不到 11% 的推理成本彻底补齐中文财报与三线/跨行表格盲区。

### 2.2 分阶段数据集验证策略

所有测试集清单与评测代码统一纳入 `doc-parser-eval` 仓库版本化管理，按三阶段执行：

- **阶段 A — 快速冒烟子集（Smoke Subset，~200 页）**
  - 按比例分层抽样：ParseBench 金融/保险/图表核心页（80 页）+ olmOCR 难例页（60 页）+ `OmniDoc-Fin-ZH` 跨行/少线财务表页（60 页）。
  - **目标**：10 分钟内完成 SIT 新模型连通性与初筛，快速拦截明显短板或格式崩坏。
- **阶段 B — 全量公共三基准（Full Benchmark）**
  - 跑通 ParseBench + olmOCR-Bench（1,403 页）+ OmniDoc-Fin-ZH（180 页），确立默认基线模型（各 VLM、传统 OCR、混合路由）的客观横评榜单。
- **阶段 C — 业务私有回归集（Private Gold）**
  - 在全量通过后作为发布前 **Must-Pass** 门禁，确保真实高频单据零严重退化。

### 2.3 “各集专评 + 总分统一”的双层评估方法

#### 第一层：Dataset-specific Evaluators（原生专评）
- **ParseBench Evaluator**：分别输出 `Tables`、`Charts`、`Content Faithfulness`、`Semantic Formatting`、`Visual Grounding` 与 `Severity-Tuned Score`。
- **olmOCR-Bench Evaluator**：执行每页确定性断言集合，输出分项及总体 `Pass Rate (0–100%)`。
- **OmniDoc-Fin-ZH Evaluator**：基于 `omnidoc/gold/*.md` 计算中文文本 `1 - NED`、财务表格 `TEDS` 与阅读顺序相似度。
- **业务私有集 Evaluator**：结构化字段 `Exact Match / F1` + 版本化锁定 Prompt 的 `LLM-as-a-Judge`。

#### 第二层：Unified Overall Score（金融场景统一归一化总分）
将底层异构指标映射到 **5 个核心能力维度**，统一归一化至 `[0, 100]`，按版本化权重矩阵合成总分：

$$\text{OverallScore} = \sum_{k=1}^{5} w_k \cdot S_k, \quad \sum_{k=1}^{5} w_k = 1$$

| 能力维度 ($S_k$) | 底层指标来源映射 | 默认权重 (`weights_v2.0`) | 核心业务意义 |
| :--- | :--- | :---: | :--- |
| **1. 金融/复杂表格还原** | ParseBench `Tables` + OmniDoc-Fin-ZH `TEDS` (`table_span`/`table_fewer_line`) + olmOCR `tables` | **30%** | 财报、保费表、估值表错一列即不可用 |
| **2. 内容忠实度与语义格式** | ParseBench `Faithfulness` & `Semantic Formatting` + OmniDoc-Fin-ZH `1 - NED` + olmOCR `old_scans`/`long_tiny_text` | **25%** | 防止漏字、幻觉及删除线/上标语义丢失 |
| **3. 版面阅读序与定位** | ParseBench `Visual Grounding` + olmOCR `multi_column`/`headers_footers` + OmniDoc-Fin-ZH `Order` | **20%** | 保障多栏研报不串行、页眉页脚不污染正文、可溯源高亮 |
| **4. 图表与公式解析** | ParseBench `Charts` + olmOCR `arxiv_math`/`old_scans_math` | **15%** | 券商研报折线/柱状图数据提取与量化/精算公式还原 |
| **5. 严重度安全与业务 E2E** | ParseBench `Severity-Aware` + 业务回归集 `F1` + 输出结构合法率 | **10%** | 对 Agent 致命错误一票降权，保障下游解析不崩 |

> **反短板掩盖原则**：总分仅用于初筛与趋势跟踪；Dashboard 与报告**必须同步展示 5 维雷达图、ParseBench 严重度告警与各集原生原始分**，防止纯文本高分掩盖中文表格或图表崩坏。

---

## 3. 维度二：评估报告与 Dashboard 设计

报告以交互式 Web Dashboard 为主载体，支持一键导出评审报告，结构分为 **三层视图 + 自助热测入口**：

### 3.1 L1 全局排行榜（Leaderboard）
- **榜单总览**：对比默认基线（传统 OCR、轻量/旗舰 VLM、混合路由）及 SIT 新接入模型在 `全部综合 / ParseBench / olmOCR-Bench / OmniDoc-Fin-ZH / 业务回归集` 下的总分、5 维分项、P95 延迟、单页成本、严重错误/死循环率与 Quality Gate 状态。
- **五维能力雷达图**：叠加勾选 2–4 个模型，一眼识别“英文强但中文财务表弱”或“文本强但图表弱”的偏科模型。
- **质量-成本 / 质量-延迟 帕累托前沿图**：直观定位高性价比模型，支撑“简单页走 OCR，复杂表格/图表页走 VLM”的路由策略。

### 3.2 L2 对比与切片分析（A/B Diff & Slice Analysis）
- 任选 Baseline 与 Candidate 模型，按跨基准核心切片横向对比涨跌：
  - **ParseBench 切片**：`pb_tables`（复杂企业表格）、`pb_charts`（财报/保险图表）、`pb_semantic_fmt`（删除线/上标/表单格式）、`pb_grounding`（视觉坐标定位）；
  - **olmOCR 切片**：`multi_column`、`arxiv_math`、`old_scans`、`headers_footers`；
  - **OmniDoc-Fin-ZH 切片**：`zh_table_span`（中文跨行合并财务表）、`zh_table_fewer_line`（中文三线/少线研报表）、`zh_insurance`（中文保险文档）。
- 同步列出各基准**原生指标对比表**（ParseBench Severity Score / Chart Acc / Table Acc、olmOCR Unit-Test Pass Rate、OmniDoc-Fin-ZH TEDS & NED、Biz Field F1）。

### 3.3 L3 样本级下钻（Badcase Inspector）
- 按严重度或退化幅度排序列出典型错例，点击展开四栏并排视图：**原始页面渲染图** + **金标 (Gold)** + **基线输出** + **候选模型输出（含 Diff 高亮与严重度标签）**。
- 支持归因打标（表格错列 / 图表漏数 / 删除线语义丢失 / 复读截断 / 中文三线表崩坏）并**一键收录至私有回归集**。

### 3.4 自助评测与 SIT 热接入入口（Self-Service Run）
- 用户在页面选择「内置模型或新注册 SIT Endpoint」+「测试集（Smoke 200p / ParseBench / olmOCR / OmniDoc-Fin-ZH 180p / 全量）」+「Prompt 与并发参数」，发起异步评测，结果自动入库并刷新 L1/L2/L3。

---

## 4. 维度三：评测执行引擎与 SIT 动态接入架构

### 4.1 核心工程结论：配置级热注册 + 契约化 SUT 解耦（不做进程内代码热启动）

面对 SIT 场景：**“服务已部署在 SIT，新模型 API 已就绪，需立刻跑测看结果，且可能伴随少量后端适配代码改动。”**

| 接入场景 | 推荐做法 | 评估平台是否重启 |
| :--- | :--- | :---: |
| **Level 1：新模型标准 API 就绪**（OpenAI-Compatible / 网关） | 在 Dashboard 配置中心填 `endpoint`、`model_name`、`prompt_template`、并发上限，秒级开跑 | **0 重启** |
| **Level 2：涉及后端适配代码改动**（如路由规则、OCR+VLM 拼接、图表后处理） | 研发在分支部署独立 SIT 预览实例或轻量 Adapter 容器，统一暴露 `POST /predict` 契约，在平台注册该 URL 即可跑测 | **0 重启** |
| **Level 3：独立依赖/离线包评测** | 打包为轻量 Docker 镜像，由评估平台按 K8s Job 临时拉起、跑完销毁 | **0 重启** |

> **为什么避免在评估平台进程内“动态生成服务/热改代码”？**  
> 共享进程热加载极易造成依赖冲突、内存泄漏、正在执行的评测任务中断以及结果脱离 Git Commit 不可复现；解耦为契约化 SUT 后，评估平台常驻稳定，所有变动隔离在被测服务侧。

### 4.2 系统总体架构（衔接 `doc-parser-eval` 评测仓库）

```mermaid
flowchart TB
    subgraph UI["前端展示与操作层 (Dashboard)"]
        L1["L1 全局榜单 & 帕累托图"]
        L2["L2 A/B 切片对比"]
        L3["L3 Badcase 样本下钻"]
        RUN["自助评测 & SIT 热注册"]
    end

    subgraph CORE["评估平台核心服务 (SIT 常驻，0 重启)"]
        API["Control Plane API"]
        REG["SUT 注册中心<br/>(Endpoint / Prompt / 并发限流)"]
        ORCH["任务编排与溯源<br/>(绑定 doc-parser-eval Git Commit)"]
        MQ["异步任务队列<br/>(分片 / 限流 / 重试 / 断点续跑)"]
        CACHE[("推理产物缓存<br/>Key: dataset+sut+commit+prompt")]
        subgraph EVAL["解耦打分器 (来自 doc-parser-eval)"]
            E1["ParseBench Evaluator<br/>(Tables/Charts/Severity)"]
            E2["olmOCR Evaluator<br/>(Deterministic Unit Tests)"]
            E3["OmniDoc-Fin-ZH Evaluator<br/>(TEDS / NED / Order)"]
            EU["Unified Scorer & Quality Gate"]
        end
    end

    subgraph SUT["被测对象层 (System Under Test)"]
        S1["Level 1: 标准 VLM API / 推理网关"]
        S2["Level 2: SIT 分支预览服务 (POST /predict)"]
        S3["Level 3: 传统 OCR / 独立容器 Job"]
    end

    UI --> API
    API --> REG
    API --> ORCH
    ORCH --> MQ
    MQ --> CACHE
    CACHE -- "Cache Miss" --> SUT
    SUT --> CACHE
    CACHE -- "Cache Hit / 推理完成" --> E1 & E2 & E3
    E1 & E2 & E3 --> EU
    EU --> ORCH
```

### 4.3 四大关键工程设计

1. **推理与打分彻底解耦**：缓存键 `(dataset_ver, sample_id, sut_id, service_commit, prompt_hash, infer_params_hash)`。修改总分权重、升级 ParseBench 严重度策略或修复打分器 Bug 时，**零成本重算全量榜单**。
2. **异步队列 + 模型级限流 + 断点续跑**：全量基准超 1,800+ 页（含 ParseBench 可达数千页），拆为页级子任务异步消费，按目标 GPU/API 限额独立限流，支持单页失败自动重试与断点续跑。
3. **统一 SUT 接口契约**：
   - **Level 1 配置示例**：
     ```json
     {
       "sut_id": "vlm-next-72b-sit",
       "adapter_type": "openai_vision",
       "endpoint": "https://vlm-gateway.example.com/v1/chat/completions",
       "model_name": "vlm-next-72b",
       "prompt_template_id": "fin_doc_to_md_v2",
       "max_concurrency": 8,
       "timeout_sec": 60
     }
     ```
   - **Level 2 定制服务契约 (`POST /predict`)**：
     ```json
     // Request
     { "request_id": "run_0042_p017", "file_url": "s3://eval-sets/omnidoc_fin/p017.pdf", "page_index": 1 }
     // Response
     {
       "content": "# 券商研报\n\n<table>...</table>",
       "format": "markdown",
       "latency_ms": 1620,
       "usage": { "prompt_tokens": 1380, "completion_tokens": 640 },
       "service_meta": { "version": "sit-feat-v2", "git_commit": "a3f91c2" }
     }
     ```
4. **全要素版本溯源**：每次评测锁定 `doc-parser-eval` 的评估代码 Commit、`dataset_version`（含 `omnidoc_fin_subset.jsonl` 哈希）、`sut_endpoint`、`service_commit`、`prompt_hash` 与 `weight_schema_version`。

---

## 5. 维度四：工程指标、上线准入红线与迭代闭环

### 5.1 多维非功能指标
- **时延**：P50 / P95 / P99 单页耗时与首字延迟（TTFT）。
- **吞吐与成本**：Pages/sec 与单页推理成本（`$/1k pages`）。
- **稳定性与严重错误率**：超时率、5xx 率、空输出率、**复读死循环截断率**、以及 ParseBench 定义的 **Critical Severity Error Rate**（如金额错列、遗漏关键表格、删除线失效值误当有效值）。

### 5.2 上线准入规则（Quality Gate）

| 门禁等级 | 判定条件 | 放行决策 |
| :--- | :--- | :--- |
| **PASS（准予放量）** | 综合总分 ≥ 基线 + 1.5 分；**且** 5 维中无任一项退化 > 1.0 分；**且** ParseBench Critical 错误率 < 1.0%；**且** `OmniDoc-Fin-ZH` 表格 TEDS 不低于基线；**且** 私有回归集 ≥ 99% 且 P95 延迟/成本在 SLA 预算内 | 允许全量或灰度放量 |
| **WARN（条件路由）** | 综合分与图表/表格显著提升，但单页成本或延迟超预算，或仅在英文/中文某一侧占优 | 允许**条件路由接入**（如按语言与版面分类器，仅复杂表格/图表页分流至该模型） |
| **FAIL（拦截）** | 业务回归集严重退化、中文财务表 TEDS 下降 > 2.0 分、或复读死循环/Critical 错误率超红线 | 阻断上线，自动导出 Top 20 退化 Badcase 派单排查 |

### 5.3 Badcase 数据飞轮
评测或线上发现高严重度错例 → 在 Dashboard L3 归因打标 → 人工复核修正金标 → 提交至 `doc-parser-eval` 私有回归集新版本（`biz_gold_vN+1`）→ 自动纳入下一轮 Quality Gate 必测。

---

## 6. 分阶段落地路线图

| 阶段 | 周期建议 | 核心交付物 | 里程碑验收 |
| :--- | :---: | :--- | :--- |
| **Phase 1：三基准底座打通** | 第 1–2 周 | ① 将 [omnidoc_fin_subset.jsonl](../data/omnidoc_fin_subset.jsonl)（180 页）复核并合入 `doc-parser-eval`；② 统一 ParseBench + olmOCR + OmniDoc-Fin-ZH 的推理产物 Schema 与双层汇总打分脚本；③ 抽取 200 页分层冒烟集 | 一键跑出首批默认基线（OCR / VLM / 混合路由）在三基准上的完整横评与统一总分 |
| **Phase 2：平台化与 SIT 热接入** | 第 3–5 周 | ① 异步评测任务队列 + 推理产物缓存；② SUT 配置注册中心（Level 1 OpenAI API + Level 2 `/predict`）；③ 交互式 Dashboard（L1/L2/L3 + 自助评测） | SIT 新模型就绪后 **10 分钟内 0 重启**完成冒烟评测并在 Dashboard 查看报告 |
| **Phase 3：门禁与数据飞轮** | 第 6–8 周 | ① 沉淀首版脱敏业务私有回归集（300+ 页）；② 接入 SIT/CI 自动化 Quality Gate；③ 打通 L3 Badcase 一键回流 `doc-parser-eval` | 每次模型/Prompt/后处理变更自动产出可审计准入评审报告 |
