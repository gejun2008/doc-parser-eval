# inf-eval

对 INF TECH（无限光年）**Infinity-Parser2** 文档解析 API 的独立技术评测。
判断能否在金融公司的文档场景下替代现状方案（Azure Document Intelligence）。

**报告的说服力不来自分数高低，来自评测过程的独立性可被验证。**
每个数字都要能追溯到：谁产生的、用什么数据、什么口径、什么时候跑的、模型版本号是什么。

## 从哪读起

**评估结论只看 `docs/` 下这 5 个文件**（英文版在 `docs/en/`，文件名相同）：

| 文件 | 内容 |
|---|---|
| `docs/briefing-deck.html` | 4 页简报，浏览器打开 |
| `docs/briefing-deck.pptx` | 同一份简报的 PowerPoint 版（由 `tools/make_briefing_pptx.py` 生成；英文版用 `tools/make_briefing_pptx_en.py`） |
| `docs/briefing-deck.md` | 同一份简报的 Markdown 版，GitHub 上直接阅读 |
| `docs/test-results.md` | 测试集与测试结果：测了什么、测出什么、每个数字的出处 |
| `docs/evaluation-report.md` | 分析报告：结论与依据、POC 范围、退出标准、评测方法 |

`docs/working/` 是工作底稿，上面两份 md 从这里引用方法与原始转录，不单独阅读：

| 你要做什么 | 读这个 |
|---|---|
| 了解项目范围与设计 | `docs/working/research-plan.md`（权威范围文档） |
| 查报告里 Azure 数字的出处 | `docs/working/report-numbers-20260923.md`（照片转录与逐条裁定，Azure 数字的唯一出处） |
| 看语料、断言、指标的口径 | `docs/working/corpus-method.md`、`assertions.md`、`assertions-method.md`、`metrics-catalog.md` |
| 在公司电脑跑 Azure DI 基线 | `docs/working/azure-di-baseline.md` |
| 向厂商提问 | `docs/working/vendor-questions.md` |
| 改代码前 | `CLAUDE.md`（工程约定与硬约束） |
| 用 AI 助手接手本项目 | `docs/working/ai-assistant-prompt.md`（起始 prompt，含口径纪律） |
| 无 git 环境下同步新版仓库 | `docs/working/sync-prompt.md`（让 AI 助手比对新旧目录、判断要重跑什么） |
| 导出成文所需数据 | `docs/working/export-prompt.md`（运行导出脚本、原样输出，不让 AI 转述数字） |
| 数据只能拍照带出时 | `docs/working/photo-numbers-prompt.md`（汇成整数表、带校验和，便于拍照与核对） |

后续方向（评测之外）：`docs/design/doc-reliability-architecture.md`，文档智能可靠性工程的总体架构设计（评测 → 质量护栏 → 解析路由 → 人工复核分流），草案，待设计评审。

已被取代、只作记录：`docs/working/executive-summary.md`（deck 的文字版）、`interim-brief.md`（中期简报）、
`report-outline.md`（成文对照表）、`corpus-results-partial.md`（第三层部分结果）。

## 当前状态（2026-09-21）

已完成并有数字：T0 端点探针、第二层 olmOCR-Bench（120 页）、
第三层自建金融场景集首轮（210 页）、T2 扰动组（42 页 × 5 种）、
T8 重复一致性（210 页 × 3 次）。约 900 次调用，原始响应全量落盘。

**三件事阻塞报告成文**：

1. **Azure DI 基线未跑**——没有基线，绝对分数按约定不能报（在公司电脑跑，约 $3.30）
2. **136 条人工核对未做**——`critical error rate` 主指标出不来
3. **厂商六条必答未回**——版本标注、计费口径、置信度、生产 SLA

已声明的缺口：贸易融资单证未覆盖（找不到合规公开源，排除过程见 `corpus-method.md`）。

## 环境

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
# 判定与扰动组另需：
uv pip install --python .venv/bin/python -r requirements-scoring.txt
.venv/bin/python -m playwright install chromium     # math 类断言要 KaTeX 渲染
cp .env.example .env                                 # 填凭证，.env 不入库
```

## 工具

| 脚本 | 作用 |
|---|---|
| `probe.py` | T0 端点探针 |
| `conn_test.py` | 连通性分层诊断（可直接发给厂商复现） |
| `fetch_olmocr_bench.py` | 第二层基准分层抽样下载（固定 seed） |
| `fetch_corpus.py` | 第三层语料下载（巨潮 / HKEX 公开接口） |
| `select_pages.py` | 确定性选页 |
| `make_assertions.py` | 断言生成（分 auto / auto_textlayer / draft 三层） |
| `review_assertions.py` | 本地 HTML 人工审核页 |
| `apply_review.py` | 审核结果合并回 YAML |
| `perturb.py` | 扰动组生成（图片输入，避开 300 DPI 重栅格化） |
| `runner.py` | 评测 runner（裸 HTTP、全量落盘、断点续跑） |
| `check.py` | 断言判定器 |
| `score_olmocr.py` | olmOCR-Bench 判定（调官方评分代码，不重写） |
| `fetch_parsebench.py` | ParseBench 500 份分层子集抽样下载（固定 seed、钉 revision） |
| `parsebench_runner.py` | ParseBench INF runner（裸 HTTP 复刻官方 doc2json + deep parsing） |
| `parsebench_azure_runner.py` | ParseBench Azure DI runner（公司网关，官方转换链） |
| `parsebench_score.py` | ParseBench 判分（官方 normalize + 官方判分器，失败按 0 分） |
| `parsebench_compare.py` | ParseBench 两系统逐文件配对比较 |
| `parsebench_report.py` | ParseBench 结果文档生成 |
| `parsebench_nodeep.py` | ParseBench deep parsing 消融（不调 API，从落盘主调用输出重建） |
| `parsebench_verify.py` | ParseBench 总结复核：总结引用数字逐项比对落盘结果，检查 analyzeResult 完整性 |
| `fetch_parsebench2.py` | ParseBench-2（v2.11）金融场景 1,000 份分层子集抽样下载（全 13 子集，含签名/表单/财报表/合同红线） |
| `parsebench2_runner.py` | ParseBench-2 通用 runner（OpenAI 兼容 VLM / 本地 PyMuPDF 基线，裸 HTTP、全量落盘、断点续跑） |
| `parsebench2_azure_runner.py` | ParseBench-2 Azure DI 基线 runner（13 子集，官方转换链） |
| `parsebench2_score.py` | ParseBench-2 判分（官方 `parse-bench==2.2.4 --next --next_only` + 金融/签名专项汇总与 95% CI） |
| `parsebench2_compare.py` | ParseBench-2 两系统逐文件配对比较（配对 bootstrap 95% CI + 符号检验） |
| `consistency.py` | 重复一致性三层分析 |
| `azure_di_runner.py` | Azure DI 基线 runner |
| `compare_systems.py` | 两系统配对对照（McNemar） |
| `make_handoff.py` | 交接包打包（扫描凭证后才允许出包） |
| `export_for_report.py` | 导出成文数据：两边配对对照、失败模式、差异样例，自动脱敏与过期检查 |
| `amount_scan.py` | 全量金额扫描：页上每个金额都与文本层对账，不抽样（抓整表遗漏） |
| `make_briefing_pptx.py` | 生成 3 页幻灯片 PPTX（需 python-pptx） |
| `relaxed_recheck.py` | 宽松口径复判：区分真实缺失与标点/字形差异，两边对称 |

## 典型流程

```bash
set -a && source .env && set +a
.venv/bin/python tools/runner.py --manifest data/corpus/run_manifest.csv --pdf-root . --task doc2md
.venv/bin/python tools/check.py runs/<run_id>
.venv/bin/python tools/compare_systems.py runs/<inf_run>/results.csv runs/<azure_run>/results.csv
```

## 不入库的目录

`data/corpus/`、`data/olmocr_bench/`、`data/perturbed/` 的图片与 PDF、
`runs/`、`probe_out/`、`review/`、`.venv/`、`.env`。

例外：`data/perturbed/*.csv` 强制入库——扰动组判定要用它把扰动图映射回原页
（`check.py --alias`），没有它就得重跑 perturb.py 才能复算。

语料按 `manifest.csv` 里的 `source_url` 可重新下载，也可从
[Release v0.1-interim](https://github.com/gejun2008/doc-parser-eval/releases/tag/v0.1-interim)
下载 `inf-eval-corpus.zip`（174.6 MB）。
ParseBench-2 1,000 份完整离线包（免 `git clone`，推荐直接下载单个完整包 `parsebench2-complete-v2.11.zip`）与分包均发布在
[Release parsebench2-data-v2.11](https://github.com/gejun2008/doc-parser-eval/releases/tag/parsebench2-data-v2.11)
（`data/parsebench2/manifest.csv` 与 `subset_meta.json` 入库，`data/parsebench2/subset/` 不入库；方法见 `docs/working/parsebench2-method.md`）。
评测证据在 `dist/evidence_20260923.zip`（约 2 MB，含全部原始响应与判定结果）。
**断言 `data/assertions/*.yaml` 入库**——那是评测的 GT。

## 三条最容易违反的纪律

1. **不合成加权总分。** 按文档族、按类型分层出数；样本不足就写「样本不足，不下结论」
2. **异常值必须查到底再报。** 本项目出现过一次判定器 bug 让通过率假性显示 9.9%
   （真实 97.9%）。错误不会只朝一个方向
3. **对自己结论不利的因素要主动写出来。** 例如 Azure 收到保留文本层的单页 PDF、
   而 GT 取自文本层，这一点可能对 Azure 有利——评测的独立性靠的就是这个
