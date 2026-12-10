# 工作区电脑 Copilot 执行 Prompt（ZIP 下载版）

> **适用前提**：目标工作区电脑无法使用 `git clone`，通过 GitHub 分支 ZIP 包同步方案与清单。  
> **分支 ZIP 直链**：`https://github.com/gejun2008/doc-parser-eval/archive/refs/heads/docs/eval-strategy-v2.zip`
>
> **关于 Copilot 能否自动下载 ZIP**：
> - **可自动下载**：若仓库为公开且本地终端（`curl` / PowerShell）可直接访问 `github.com`，Copilot Agent Mode 可执行终端命令自动下载并解压。
> - **需手动下载**：若仓库为私有（无本地 PAT）或工作区仅浏览器可访问 GitHub、终端被代理/防火墙拦截，请先在浏览器打开上方 ZIP 直链下载并解压到工作区目录，再将下方 Prompt 粘贴给 Copilot。

---

## 直接复制给 Copilot 的 Prompt

```markdown
请按以下步骤在当前工作区获取并解读最新的文档智能模型评估方案与演示原型（注意：当前环境无法使用 git clone，全部基于 ZIP 包方式），然后基于本地数据准备正式的评估分析报告：

### 1. 获取并解压方案包（无 git clone，仅 ZIP 方式）
目标分支 ZIP 地址：
`https://github.com/gejun2008/doc-parser-eval/archive/refs/heads/docs/eval-strategy-v2.zip`

请按顺序执行：
1. 先检查当前工作区是否已经存在解压后的目录（例如 `doc-parser-eval-docs-eval-strategy-v2/` 或 `doc-parser-eval/`，且包含 `docs/model_evaluation_strategy_report.md`）。
2. 如果尚未存在，先尝试使用当前系统终端工具下载并解压到当前工作区：
   - macOS / Linux：`curl -fSL -o eval-strategy-v2.zip "https://github.com/gejun2008/doc-parser-eval/archive/refs/heads/docs/eval-strategy-v2.zip" && unzip -o eval-strategy-v2.zip`
   - Windows PowerShell：`Invoke-WebRequest -Uri "https://github.com/gejun2008/doc-parser-eval/archive/refs/heads/docs/eval-strategy-v2.zip" -OutFile "eval-strategy-v2.zip"; Expand-Archive -Path "eval-strategy-v2.zip" -DestinationPath "." -Force`
3. 如果下载失败（例如返回 404 私有仓库无权限、网络超时或公司代理拦截），**请立即停止重试**，明确告诉我失败原因，并提示我在浏览器手动下载上述 ZIP 链接并解压到当前工作区目录后再继续。

### 2. 解读核心文件并打开交互式 Demo 预览
确认目录就绪后，请先完整阅读以下 3 个核心文件，对齐评估思路：
1. `docs/model_evaluation_strategy_report.md`（v2.0 四维评估策略与 SIT 0 重启接入架构）
2. `data/omnidoc_fin_subset.jsonl`（180 页中文金融/股市/保险精选子集清单）
3. `docs/eval_dashboard_demo.html`（零依赖交互式评估看板原型）

阅读完成后：
- 在本地浏览器中打开 `docs/eval_dashboard_demo.html` 供我直观预览（macOS 可用 `open`，Windows 可用 `start`，或直接提供本地路径）；
- 简要盘点当前目录中已有的评测脚本、数据集与历史评测产物。

### 3. 对齐核心评估策略与本地数据盘点
本次评估统一采用 **三基准互补方案（场景 A）**：
- **ParseBench**：英文企业金融/保险/图表与严重度加权评分（主集）；
- **olmOCR-Bench**：1,403 页确定性单元测试压测集（基础硬实力）；
- **OmniDoc-Fin-ZH**：`data/omnidoc_fin_subset.jsonl` 指定的 180 页中文金融/研报/保险精选子集（中文复杂财务表补盲）；
- **统一总分权重 (`weights_v2.0`)**：金融/复杂表格 30% + 忠实度与语义格式 25% + 版面阅读序与定位 20% + 图表与公式解析 15% + 严重度安全与业务 E2E 10%（底层必须保留各基准原生指标，防止总分掩盖短板）；
- **SIT 接入原则**：评估平台 0 重启，标准模型 API 走 Level 1 配置热注册，涉及后端适配代码改动的新服务走独立分支实例 + Level 2 统一 `POST /predict` 契约，坚持「推理与打分解耦 + 产物缓存」。

请扫描当前电脑工作区已有哪些本地数据集、推理输出、路由日志或打分结果，列出数据完备度与缺口，并给出可立即执行的跑测方案（优先用 200 页分层冒烟子集跑通闭环）。

### 4. 准备正式分析报告与汇报产出
基于本地真实跑测数据与上述策略框架，准备正式分析报告，需覆盖：
1. **L1 全局横评**：各基线模型（传统 OCR / VLM / 混合路由）在三基准上的原生指标、统一总分、P95 延迟、单页成本与帕累托最优分析；
2. **L2 切片与路由分析**：按表格（`table_span` / 少线表）、图表、删除线语义、多栏、老旧扫描等切片对比涨跌，量化多路路由分流收益；
3. **L3 Badcase 归因与门禁结论**：汇总 Top 典型错例与归因，依据 Quality Gate（总分增量、Critical 错误率 < 1%、中文财务表 TEDS 不退化、SLA 达标）给出放量 / 条件路由 / 拦截建议；
4. 将真实跑测结果回填生成新版交互式看板 HTML 与 Markdown 评审报告。

### 5. 合规与安全红线（必须严格遵守）
- 严禁在任何代码、报告、Demo、配置或导出文件中写入任何公司/组织/客户名称、内网域名或工作邮箱；示例域名统一使用 `example.com`。
- 所有文件改动先在本地完成并进行关键词脱敏扫描，展示变更摘要经我确认后再导出或对外分享。
```
