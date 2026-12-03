# ParseBench-2 金融场景 1,000 份评测口径说明

## 1. 背景与升级动机

相比 ParseBench-1，**ParseBench-2（v2.11）** 做了三项对金融机构至关重要的升级：

1. **严重度封顶评分（Severity-Aware Scoring）**：单页得分取“内容恢复度”与“严重度上限（floor cap）”的较小值。
   - **Critical（-0.10 封顶）**：改动数字/丢小数点、表头错位、翻转否定词、勾选框状态翻转、**在空白栏胡编内容**、**在未签名栏声称已签名**；
   - **Major（-0.05 封顶）**：漏掉已填字段、金额截断/四舍五入、**漏掉真实签名**、勾选状态丢失；
   - **Harmless（0 扣分）**：HTML 与 Markdown 表格语法切换、货币/千分位格式变体、日期格式变体、无害排版差异。
2. **新增 Forms 维度（600 页）**：专门评测真实表单的键值绑定、勾选框、空白栏防幻觉与**签名字段（`value_type=signature`）**。
3. **新增金融与合同专项子集**：`financial_tables`（财报表）、`insurance_filing_tables`（SERFF 保险精算表）、`complex_table_headers`（复杂多层表头）、`dense_tables`（高密度宽表）、`headings`（含金融报告层级）、`strikeout` / `underline`（合同红线修订删除线与下划线）。

---

## 2. 1,000 份金融场景分层设计

为兼顾**官方 6 维体系完整性**（全部 13 个官方子集均有覆盖，可直接产出官方 `_next_score.json`）与**金融机构业务权重**，抽样脚本 `tools/fetch_parsebench2.py` 采用固定种子（`seed=20261203`）与固定 HF revision（`1eb046be709727ed0bbd6f8e0f343049123aec60`，`v2.11`）完成分层：

1. **表格维度占 41%（410 份）**
   - `financial_tables` 130 份（130 份不同财报/年报，单文档上限 ≤2 页）
   - `insurance_filing_tables` 70 份（70 份不同 SERFF 保险费率/精算申报）
   - `complex_table_headers` 70 份（47 人工视觉复核 + 23 自动挖掘，重点测多层 `colspan`/`rowspan` 表头链）
   - `dense_tables` 70 份（全量纳入 17 份 `gt_reviewed` + 横版/竖版高密度数值表）
   - `tables` 70 份（48 份金融/企业表格 + 22 份通用表格）
2. **表单与签名专项占 22%（220 份）**
   - `forms` 160 份：**100% 纳入全量 121 份含 GT 签名字段页面**（95 已填 + 26 空白签名页），叠加 20 份无签名空白表单（合计 46 份空白表单防幻觉）与 19 份勾选框/文本已填表单。
   - `fillable_forms` 60 份：**100% 纳入全量 44 份含 GT 签名字段 AcroForm 页面** + 16 份勾选框/文本 AcroForm。
   - 两子集共覆盖 **ParseBench-2 全部 165 份签名表单页（312 个 GT 签名字段）**与 **169 份含勾选框表单页**。
3. **正文与手写/签章专项占 10%（100 份，同时参评 Text 与 Formatting）**
   - **100% 纳入全量 15 份手写/签章页面**（含 `text_handwritting__signatures.pdf`、`text_handwritting__contract.pdf`、`text_misc__docusigned.pdf`、`text_ocr__courtSignature.pdf` 等），其余 85 份按 `ocr`、`multicolumns`、`dense`、`simple`、`multilang`、`misc`、`sparse` 分层。
4. **合同红线与财报层级占 10%（100 份）**
   - `headings` 30 份（22 份 `financial` + 8 份 `general`）
   - `strikeout` 35 份（覆盖合同行内删除线、表格内删除线、法律红线修订 + 6 份 `hard-negative`）
   - `underline` 35 份（覆盖合同修订下划线、法律红线、表格框线 + 8 份 `hard-negative`，防止把超链接或单元格边框误判为下划线）
5. **合规可审计视觉定位（Layout）占 9%（90 份）**
   - 优先纳入全量 18 份含签名定位页，叠加 `financial_reports`、`finance`、`acroforms`、`handwritting`、`redlines`、`scanWithTextLayer` 与 `.jpg` 扫描图页，用于检验 bbox 溯源与审计定位能力。
6. **金融与宏观图表（Charts）占 8%（80 份）**
   - 按 `exact`（32）、`need_estimate`（36）、`3d_chart`（12）分层，来源上限 ≤2 页。

---

## 3. 评测纪律（继承自 `doc-parser-eval`）

1. **零重写判分逻辑**：`tools/parsebench2_score.py` 严格调用官方 `parse-bench==2.2.4` CLI 的 `evaluation run --next=... --next_only`，所有 1,000 份 `.test.json` 和 `.md` GT 均从 HF 原样拉取。
2. **禁止跳过失败页**：调用超时、报错或输出为空的页面，统一补写空 `ParseOutput(markdown="")` 进入分母按 0 分判，并在 `parsebench2_summary.json` 中单独列出 `empty_output_files`。
3. **不可跨版本/跨全量直比**：
   - ParseBench-2（severity-aware）与 ParseBench-1 分数体系完全不同，不可直接比较；
   - 本套件为 1,000 份金融加权子集，不可直接与官方 4,317 份全量榜单数字比绝对值，须在同一 1,000 份子集上对候选方案与基线做逐文件配对比较（`tools/parsebench2_compare.py`）。
4. **统计显著性约束**：`parsebench2_compare.py` 同时报告 `both_output`（纯质量对比）与 `all_including_empty`（含接口稳定性）；分层配对数 `n < 20` 标注“样本不足，不下结论”，95% CI 跨 0 或双侧符号检验 `p >= 0.05` 标注“未观察到显著差异”。
5. **版本共同钉死**：升级数据集（如 v2.11 → 未来版本）或 `parse-bench` CLI 版本时，应对留存的历史输出重跑打分，避免口径混用。

---

## 4. 离线下载 zip 与运行方式（无需 `git clone`）

从 [Release `parsebench2-data-v2.11`](https://github.com/gejun2008/doc-parser-eval/releases/tag/parsebench2-data-v2.11) 浏览器直接下载 **`parsebench2-complete-v2.11.zip`**（约 188 MB，一步到位，内含全部脚本、清单、1,000 份测试集 + GT 与官方 v2.2.4 源码）；若内网易断流，也可改为下载 `parsebench2-scripts-manifest.zip` + 5 个分包解压到同一目录。

```bash
# 1. 解压完整包并进入目录（Windows 直接右键解压）
unzip parsebench2-complete-v2.11.zip
cd parsebench2-fin-suite-v2.11

# 2. 创建独立 Python 3.12 判分环境（与 v1 的 .venv-parsebench 完全隔离）
uv venv -p 3.12 tools/vendor/.venv-parsebench2
uv pip install --python tools/vendor/.venv-parsebench2/bin/python \
  -e "tools/vendor/parsebench2_src[fast,azure]" requests pymupdf pillow

# 3. 运行与判分（任选一种）
# 方式 A：接入任意外部/自研解析器（将 Markdown 写入 runs/<run_id>/markdown/<subset>/<stem>.md）
tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py \
  runs/<run_id> --pipeline my_parser --from-markdown

# 方式 B：内置通用 VLM / Azure DI runner
tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_runner.py --mode openai_vlm --pipeline my_vlm --concurrency 4
tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_azure_runner.py --concurrency 4
tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py runs/<run_id> --pipeline azure_di_layout

# 方式 C：两系统逐文件配对比较（含签名/表单/财报表/合同红线专项切片）
python3 tools/parsebench2_compare.py \
  runs/<run_a>/parsebench2_per_file.csv runs/<run_b>/parsebench2_per_file.csv \
  --name-a SystemA --name-b AzureDI -o compare_a_vs_azure.json
```
