#!/usr/bin/env python3
"""
ParseBench-2 正式判分与金融专项汇总脚本（基于官方 parse-bench >= 2.2.4）

参考 doc-parser-eval/tools/parsebench_score.py 的工程原则，适配 ParseBench-2（v2.11 / 13 子集 / 6 维度 /
Severity-Aware 严重度加权评分）：
  1. 判分逻辑零重写：100% 调用官方 `parse-bench evaluation run --next=... --next_only`
  2. 支持两种输入格式：
     - 官方 raw 模式（默认）：<run_dir>/parsebench2/<subset>/<pipeline>/*.raw.json
       调官方 provider.normalize()（不实例化 provider，无需服务端凭证）-> *.result.json
     - 通用 Markdown 模式（--from-markdown）：<run_dir>/markdown/<subset>/<stem>.md
       （可选同目录 <stem>.layout.json 供 layout 维度 bbox 评测）直接封装为标准 *.result.json
  3. 失败/空输出兜底：对调用失败或空输出文件强制写空 ParseOutput(markdown="")，计入分母按 0 分判，
     防止官方判分器忽略缺失文件导致分数虚高
  4. 输出金融场景专项切面（签名专项、空白表单防幻觉、勾选框、财报/保险/复杂表头/超密表格、合同红线修订、
     手写文本、合规视觉定位）+ 严重度事件统计（critical/major/minor）+ bootstrap 95% CI

必须在独立环境 tools/vendor/.venv-parsebench2（Python >= 3.12）里运行：
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py runs/<run_id> --pipeline <name>
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py runs/<run_id> --pipeline custom_md --from-markdown
"""

from __future__ import annotations

import argparse
import csv
import importlib
import json
import math
import os
import random
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ParseBench-2 官方 13 个子集及其对应的主指标名
SUBSET_PRIMARY_METRICS: dict[str, list[tuple[str, str]]] = {
    # subset -> [(dimension_name, metric_name), ...]
    "text": [("text", "text_next"), ("formatting", "formatting_v2")],
    "headings": [("formatting", "formatting_v2")],
    "strikeout": [("formatting", "formatting_v2")],
    "underline": [("formatting", "formatting_v2")],
    "tables": [("tables", "table_next")],
    "complex_table_headers": [("tables", "table_next")],
    "financial_tables": [("tables", "table_next")],
    "insurance_filing_tables": [("tables", "table_next")],
    "dense_tables": [("tables", "table_next")],
    "charts": [("charts", "chart_next")],
    "layout": [("layout", "layout_grounding_pass_rate")],
    "forms": [("forms", "forms_v2")],
    "fillable_forms": [("forms", "forms_v2")],
}

ALL_SUBSETS = list(SUBSET_PRIMARY_METRICS.keys())


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def boot_ci(vals: list[float], n_boot: int = 2000, seed: int = 20261203) -> list[float] | None:
    """非参数 bootstrap 95% 置信区间。"""
    if len(vals) < 2:
        return None
    rng = random.Random(seed)
    n = len(vals)
    means = sorted(sum(vals[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    lo = means[int(0.025 * n_boot)]
    hi = means[int(0.975 * n_boot)]
    return [round(lo, 4), round(hi, 4)]


def provider_for(pipeline_name: str):
    from parse_bench.inference.pipelines import get_pipeline
    from parse_bench.inference.providers.registry import _PROVIDER_REGISTRY

    spec = get_pipeline(pipeline_name)
    if spec.provider_name not in _PROVIDER_REGISTRY:
        importlib.import_module(f"parse_bench.inference.providers.parse.{spec.provider_name}")
    cls = _PROVIDER_REGISTRY[spec.provider_name]
    return spec, cls.__new__(cls)  # 不执行 __init__，避免要求云端凭证或连接服务


def make_empty_result(
    example_id: str,
    source_file_path: str,
    pipeline_name: str,
    raw_output: Any = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    latency_in_ms: int = 0,
):
    from parse_bench.schemas.parse_output import ParseOutput
    from parse_bench.schemas.pipeline_io import InferenceRequest, InferenceResult
    from parse_bench.schemas.product import ProductType

    ts = datetime.now(timezone.utc)
    return InferenceResult(
        request=InferenceRequest(
            example_id=example_id,
            source_file_path=source_file_path,
            product_type=ProductType.PARSE,
        ),
        pipeline_name=pipeline_name,
        product_type=ProductType.PARSE,
        raw_output=raw_output if raw_output is not None else {},
        output=ParseOutput(
            task_type="parse",
            example_id=example_id,
            pipeline_name=pipeline_name,
            pages=[],
            layout_pages=[],
            markdown="",
        ),
        started_at=started_at or ts,
        completed_at=completed_at or ts,
        latency_in_ms=latency_in_ms,
    )


def build_results_from_raw(
    run_base: Path, pipeline_name: str, manifest_rows: list[dict], input_dir: Path
) -> tuple[int, list[str], list[dict]]:
    """将各子集目录下的 *.raw.json 经官方 provider.normalize() 转为 *.result.json，并补齐缺失/空输出。"""
    from parse_bench.schemas.pipeline_io import RawInferenceResult

    _, prov = provider_for(pipeline_name)
    empty: list[str] = []
    errors: list[dict] = []
    n = 0

    for row in manifest_rows:
        sub = row["subset"]
        test_id = row["test_id"]
        stem = test_id.split("/", 1)[1]
        sub_out = run_base / sub / pipeline_name
        sub_out.mkdir(parents=True, exist_ok=True)
        raw_path = sub_out / f"{stem}.raw.json"
        res_path = sub_out / f"{stem}.result.json"
        src_path = str((input_dir / row["document"]).resolve())

        if not raw_path.exists():
            # 缺失结果也显式落盘空 result.json，防止官方判分器跳过而抬高分母
            res = make_empty_result(test_id, src_path, pipeline_name, raw_output={"_missing": True})
            empty.append(test_id)
            errors.append({"example_id": test_id, "error": "missing_raw_file"})
        else:
            raw = RawInferenceResult.model_validate(json.loads(raw_path.read_text(encoding="utf-8")))
            try:
                res = prov.normalize(raw)
                if not (res.output.markdown or "").strip():
                    empty.append(test_id)
            except Exception as e:  # noqa: BLE001
                res = make_empty_result(
                    raw.request.example_id,
                    raw.request.source_file_path,
                    raw.pipeline_name,
                    raw_output=raw.raw_output,
                    started_at=raw.started_at,
                    completed_at=raw.completed_at,
                    latency_in_ms=raw.latency_in_ms,
                )
                empty.append(test_id)
                errors.append({"example_id": test_id, "error": f"{type(e).__name__}: {e}"[:300]})
        res_path.write_text(res.model_dump_json(), encoding="utf-8")
        n += 1
    return n, empty, errors


def build_results_from_markdown(
    run_dir: Path, run_base: Path, pipeline_name: str, manifest_rows: list[dict], input_dir: Path
) -> tuple[int, list[str], list[dict]]:
    """从 <run_dir>/markdown/<subset>/<stem>.md（及可选 <stem>.layout.json）生成标准 *.result.json。"""
    from parse_bench.schemas.parse_output import ParseLayoutPageIR, ParseOutput
    from parse_bench.schemas.pipeline_io import InferenceRequest, InferenceResult
    from parse_bench.schemas.product import ProductType

    md_root = run_dir / "markdown"
    if not md_root.is_dir():
        sys.exit(f"Markdown 目录不存在: {md_root}")

    empty: list[str] = []
    errors: list[dict] = []
    n = 0
    ts = datetime.now(timezone.utc)

    for row in manifest_rows:
        sub = row["subset"]
        test_id = row["test_id"]
        stem = test_id.split("/", 1)[1]
        sub_out = run_base / sub / pipeline_name
        sub_out.mkdir(parents=True, exist_ok=True)
        res_path = sub_out / f"{stem}.result.json"
        src_path = str((input_dir / row["document"]).resolve())
        md_path = md_root / sub / f"{stem}.md"
        layout_path = md_root / sub / f"{stem}.layout.json"

        md_text = md_path.read_text(encoding="utf-8") if md_path.exists() else ""
        if not md_text.strip():
            empty.append(test_id)
            if not md_path.exists():
                errors.append({"example_id": test_id, "error": "missing_markdown_file"})

        layout_pages = []
        if layout_path.exists():
            try:
                raw_lp = json.loads(layout_path.read_text(encoding="utf-8"))
                if isinstance(raw_lp, list):
                    layout_pages = [ParseLayoutPageIR.model_validate(x) for x in raw_lp]
            except Exception as e:  # noqa: BLE001
                errors.append({"example_id": test_id, "error": f"layout_json_error: {e}"[:300]})

        res = InferenceResult(
            request=InferenceRequest(
                example_id=test_id,
                source_file_path=src_path,
                product_type=ProductType.PARSE,
            ),
            pipeline_name=pipeline_name,
            product_type=ProductType.PARSE,
            raw_output={"source": str(md_path)},
            output=ParseOutput(
                task_type="parse",
                example_id=test_id,
                pipeline_name=pipeline_name,
                pages=[],
                layout_pages=layout_pages,
                markdown=md_text,
            ),
            started_at=ts,
            completed_at=ts,
            latency_in_ms=0,
        )
        res_path.write_text(res.model_dump_json(), encoding="utf-8")
        n += 1
    return n, empty, errors


def run_official_eval(
    run_base: Path,
    score_dir: Path,
    pipeline_name: str,
    input_dir: Path,
    subsets: list[str],
    max_workers: int | None = None,
    export_html: bool = False,
) -> None:
    """调用官方 parse-bench evaluation run --next=... --next_only。"""
    exe = Path(sys.executable).with_name("parse-bench")
    if not exe.exists():
        exe = exe.with_suffix(".exe")
    if not exe.exists():
        sys.exit(f"找不到 parse-bench 可执行文件: {exe}（请用 tools/vendor/.venv-parsebench2/bin/python 运行）")

    pairs = []
    for sub in subsets:
        res_dir = (run_base / sub / pipeline_name).resolve()
        tc_dir = (input_dir / sub).resolve()
        if res_dir.is_dir() and any(res_dir.glob("*.result.json")):
            pairs.append(f"{sub}={res_dir}::{tc_dir}")
    if not pairs:
        sys.exit(f"未在 {run_base} 下找到任何 *.result.json")

    cmd = [
        str(exe),
        "evaluation",
        "run",
        str(run_base.resolve()),
        "--report_dir",
        str(score_dir.resolve()),
        f"--next={','.join(pairs)}",
        "--next_only",
        "--export_csv",
        "True",
        "--export_rule_csv",
        "False",
        "--export_markdown",
        "True",
        "--export_html",
        "True" if export_html else "False",
    ]
    if max_workers:
        cmd.extend(["--max_workers", str(max_workers)])

    print("$", " ".join(cmd[:7]), f"--next=<{len(pairs)} subsets>", *cmd[8:], flush=True)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    r = subprocess.run(cmd, env=env)
    if r.returncode != 0:
        sys.exit(f"官方 parse-bench 判分失败（exit={r.returncode}）")


def run_official_rescore(
    run_base: Path,
    score_dir: Path,
    pipeline_name: str,
    subsets: list[str],
    policy_path: Path,
) -> None:
    exe = Path(sys.executable).with_name("parse-bench")
    if not exe.exists():
        exe = exe.with_suffix(".exe")
    pairs = [
        f"{sub}={(run_base / sub / pipeline_name).resolve()}"
        for sub in subsets
        if (run_base / sub / pipeline_name / "_evaluation_report.json").exists()
    ]
    cmd = [
        str(exe),
        "rescore",
        str(run_base.resolve()),
        "--policy",
        str(policy_path.resolve()),
        "--report_dir",
        str(score_dir.resolve()),
        f"--next={','.join(pairs)}",
    ]
    print("$", " ".join(cmd[:7]), f"--next=<{len(pairs)} subsets>", flush=True)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    r = subprocess.run(cmd, env=env)
    if r.returncode != 0:
        sys.exit(f"官方 rescore 失败（exit={r.returncode}）")


def extract_severity_counts(metric_obj: dict) -> tuple[int, int, int, Counter]:
    """从官方 MetricValue.metadata 提取严重度计数与事件明细（兼容各 *_next / *_v2 指标）。"""
    md = metric_obj.get("metadata") or {}
    crit = maj = mino = 0
    kinds: Counter = Counter()

    # 1. 常见汇总计数键
    for k, target in (
        ("critical", "c"), ("n_critical", "c"), ("critical_count", "c"),
        ("major", "m"), ("n_major", "m"), ("major_count", "m"),
        ("minor", "n"), ("n_minor", "n"), ("minor_count", "n"),
    ):
        v = md.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            if target == "c":
                crit = max(crit, int(v))
            elif target == "m":
                maj = max(maj, int(v))
            else:
                mino = max(mino, int(v))

    sev_counts = md.get("severity_counts") or md.get("counts")
    if isinstance(sev_counts, dict):
        for sk, sv in sev_counts.items():
            if isinstance(sv, (int, float)):
                skl = str(sk).lower()
                if skl == "critical":
                    crit = max(crit, int(sv))
                elif skl == "major":
                    maj = max(maj, int(sv))
                elif skl == "minor":
                    mino = max(mino, int(sv))

    # 2. 事件明细列表（events / issues / errors / findings）
    for list_key in ("events", "issues", "errors", "findings"):
        ev_list = md.get(list_key)
        if not isinstance(ev_list, list):
            continue
        c2 = m2 = n2 = 0
        for ev in ev_list:
            if not isinstance(ev, dict):
                continue
            sev = str(ev.get("severity") or ev.get("level") or "").lower()
            kind = str(ev.get("kind") or ev.get("type") or ev.get("error_type") or ev.get("reason") or "")
            if sev == "critical":
                c2 += 1
            elif sev == "major":
                m2 += 1
            elif sev == "minor":
                n2 += 1
            if kind:
                kinds[f"{sev}:{kind}" if sev else kind] += 1
        crit, maj, mino = max(crit, c2), max(maj, m2), max(mino, n2)

    # 3. 兼容 event_counts / error_counts 字典
    for dict_key in ("event_counts", "error_counts", "kind_counts"):
        ec = md.get(dict_key)
        if isinstance(ec, dict):
            for k, v in ec.items():
                if isinstance(v, (int, float)) and v > 0:
                    kinds[str(k)] += int(v)

    return crit, maj, mino, kinds


def summarize_scores(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0, "mean": None, "ci95": None}
    return {
        "n": len(vals),
        "mean": round(statistics.fmean(vals), 4),
        "ci95": boot_ci(vals),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Score a ParseBench-2 run with official CLI v2.2.4+")
    ap.add_argument("run_dir", help="运行目录，如 runs/parsebench2_azure_20261203T...")
    ap.add_argument("--pipeline", default="custom_parser", help="pipeline 名称（默认 custom_parser）")
    ap.add_argument("--input-dir", default="data/parsebench2/subset", help="ParseBench-2 子集目录")
    ap.add_argument("--manifest", default="data/parsebench2/manifest.csv", help="1,000 份样本 manifest.csv")
    ap.add_argument("--subsets", default="", help="只评测逗号分隔的部分子集（默认全量 13 个）")
    ap.add_argument("--from-markdown", action="store_true", help="从 <run_dir>/markdown/<subset>/<stem>.md 构建结果")
    ap.add_argument("--ready-results", action="store_true", help="跳过 normalize，直接使用已有 *.result.json")
    ap.add_argument("--only-present", action="store_true", help="仅汇总已有输出的文件（仅用于 --limit 冒烟验证；正式评测禁止开启）")
    ap.add_argument("--skip-official", action="store_true", help="跳过官方判分，仅重算金融专项汇总")
    ap.add_argument("--policy", default="", help="可选 Metric Lab policy JSON，执行官方 rescore")
    ap.add_argument("--max-workers", type=int, default=None)
    ap.add_argument("--export-html", action="store_true", help="导出官方交互式 HTML 报告")
    args = ap.parse_args()

    import parse_bench

    run_dir = Path(args.run_dir)
    input_dir = Path(args.input_dir)
    run_base = run_dir / "parsebench2"
    score_dir = run_base / "_score" / args.pipeline
    score_dir.mkdir(parents=True, exist_ok=True)

    manifest_rows = list(csv.DictReader(open(args.manifest, encoding="utf-8")))
    subsets = [s.strip() for s in args.subsets.split(",") if s.strip()] if args.subsets else ALL_SUBSETS
    manifest_rows = [r for r in manifest_rows if r["subset"] in set(subsets)]
    if args.only_present:
        filtered = []
        for r in manifest_rows:
            stem = r["test_id"].split("/", 1)[1]
            if args.from_markdown:
                p = run_dir / "markdown" / r["subset"] / f"{stem}.md"
            elif args.ready_results:
                p = run_base / r["subset"] / args.pipeline / f"{stem}.result.json"
            else:
                p = run_base / r["subset"] / args.pipeline / f"{stem}.raw.json"
            if p.exists():
                filtered.append(r)
        manifest_rows = filtered
    by_test_id = {r["test_id"]: r for r in manifest_rows}

    norm_log_path = score_dir / "_normalize_log.json"
    if not args.skip_official:
        if args.from_markdown:
            n, empty, errors = build_results_from_markdown(
                run_dir, run_base, args.pipeline, manifest_rows, input_dir
            )
            norm_mode = "from_markdown"
        elif args.ready_results:
            empty = []
            errors = []
            n = 0
            for r in manifest_rows:
                stem = r["test_id"].split("/", 1)[1]
                p = run_base / r["subset"] / args.pipeline / f"{stem}.result.json"
                if not p.exists():
                    p.parent.mkdir(parents=True, exist_ok=True)
                    er = make_empty_result(
                        r["test_id"], str((input_dir / r["document"]).resolve()), args.pipeline
                    )
                    p.write_text(er.model_dump_json(), encoding="utf-8")
                    empty.append(r["test_id"])
                    errors.append({"example_id": r["test_id"], "error": "missing_result_json"})
                else:
                    obj = json.loads(p.read_text(encoding="utf-8"))
                    if not (obj.get("output", {}).get("markdown") or "").strip():
                        empty.append(r["test_id"])
                n += 1
            norm_mode = "ready_results"
        else:
            n, empty, errors = build_results_from_raw(run_base, args.pipeline, manifest_rows, input_dir)
            norm_mode = "official_provider_normalize"

        print(f"准备结果完成（{norm_mode}）：{n} 份，空输出/缺失 {len(empty)} 份", flush=True)
        norm_log_path.write_text(
            json.dumps(
                {"mode": norm_mode, "n": n, "empty_output_files": empty, "errors": errors},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        run_official_eval(
            run_base=run_base,
            score_dir=score_dir,
            pipeline_name=args.pipeline,
            input_dir=input_dir,
            subsets=subsets,
            max_workers=args.max_workers,
            export_html=args.export_html,
        )

    if args.policy:
        run_official_rescore(run_base, score_dir, args.pipeline, subsets, Path(args.policy))

    norm_log = (
        json.loads(norm_log_path.read_text(encoding="utf-8"))
        if norm_log_path.exists()
        else {"mode": "unknown", "empty_output_files": [], "errors": []}
    )
    empty_set = set(norm_log.get("empty_output_files", []))

    next_score_path = score_dir / "_next_score.json"
    official_next = (
        json.loads(next_score_path.read_text(encoding="utf-8")) if next_score_path.exists() else {}
    )

    per_file_rows: list[dict[str, Any]] = []
    subset_summaries: dict[str, Any] = {}
    special_slices: dict[str, list[float]] = defaultdict(list)
    event_totals_by_sub: dict[str, Counter] = defaultdict(Counter)
    sig_form_events: Counter = Counter()

    for sub in subsets:
        rep_path = run_base / sub / args.pipeline / "_evaluation_report.json"
        if not rep_path.exists():
            subset_summaries[sub] = {"status": "missing_report"}
            continue
        rep = json.loads(rep_path.read_text(encoding="utf-8"))
        per_ex = rep.get("per_example_results") or []

        for dim_name, metric_name in SUBSET_PRIMARY_METRICS[sub]:
            scores: list[float] = []
            by_stratum: dict[str, list[float]] = defaultdict(list)
            sub_crit = sub_maj = sub_min = 0

            for ex in per_ex:
                tid = ex.get("test_id") or ex.get("example_id") or ""
                if "#q" in tid:
                    continue
                m = by_test_id.get(tid)
                if m is None and "/" not in tid:
                    m = by_test_id.get(f"{sub}/{tid}")
                if m is None:
                    continue

                metric_map = {mo.get("metric_name"): mo for mo in (ex.get("metrics") or [])}
                metric_obj = metric_map.get(metric_name)
                if metric_obj is None:
                    val = 0.0
                    crit = maj = mino = 0
                    ev_kinds: Counter = Counter()
                else:
                    raw_v = metric_obj.get("value")
                    val = float(raw_v) if raw_v is not None and math.isfinite(float(raw_v)) else 0.0
                    crit, maj, mino, ev_kinds = extract_severity_counts(metric_obj)

                # 提取官方 forms_v2 细分专项指标（签名、勾选框、空白防幻觉、已填字段）
                if sub in ("forms", "fillable_forms"):
                    for sub_m, slice_k in (
                        ("forms_v2_signatures", "official_submetric_forms_v2_signatures"),
                        ("forms_v2_checkboxes", "official_submetric_forms_v2_checkboxes"),
                        ("forms_v2_empty", "official_submetric_forms_v2_empty"),
                        ("forms_v2_filled", "official_submetric_forms_v2_filled"),
                    ):
                        smo = metric_map.get(sub_m)
                        if smo is not None and smo.get("value") is not None:
                            sv = float(smo["value"])
                            if math.isfinite(sv):
                                special_slices[slice_k].append(sv)

                scores.append(val)
                by_stratum[m["stratum"]].append(val)
                sub_crit += crit
                sub_maj += maj
                sub_min += mino
                event_totals_by_sub[f"{sub}:{metric_name}"].update(ev_kinds)

                # 金融场景专项切片
                is_sig = m["has_signature"] == "1"
                is_cb = m["has_checkbox"] == "1"
                is_blank = m["is_blank_form"] == "1"
                is_hw = m["has_handwriting"] == "1"
                is_fin = m["is_financial_domain"] == "1"

                if sub in ("forms", "fillable_forms"):
                    special_slices["forms_all"].append(val)
                    if is_sig:
                        special_slices["forms_with_signature"].append(val)
                        sig_form_events.update(ev_kinds)
                    if is_blank:
                        special_slices["forms_blank_hallucination"].append(val)
                    if is_cb:
                        special_slices["forms_with_checkbox"].append(val)
                if sub in ("tables", "financial_tables", "insurance_filing_tables",
                           "complex_table_headers", "dense_tables"):
                    special_slices["tables_all"].append(val)
                    if is_fin:
                        special_slices["tables_financial_and_insurance"].append(val)
                if sub == "text" and dim_name == "text":
                    if is_hw or is_sig:
                        special_slices["text_handwriting_and_signature"].append(val)
                if sub in ("strikeout", "underline"):
                    special_slices["contract_redlines_strikeout_underline"].append(val)
                    if m["stratum"] == "hard-negative":
                        special_slices["contract_redlines_hard_negative"].append(val)
                if sub == "layout" and (is_fin or is_sig or is_hw):
                    special_slices["layout_audit_financial_and_signature"].append(val)

                per_file_rows.append({
                    "dimension": dim_name,
                    "subset": sub,
                    "metric": metric_name,
                    "test_id": m["test_id"],
                    "stratum": m["stratum"],
                    "source_doc": m["source_doc"],
                    "has_signature": m["has_signature"],
                    "n_signature_fields": m["n_signature_fields"],
                    "has_checkbox": m["has_checkbox"],
                    "is_blank_form": m["is_blank_form"],
                    "has_handwriting": m["has_handwriting"],
                    "is_financial_domain": m["is_financial_domain"],
                    "score": round(val, 6),
                    "critical_events": crit,
                    "major_events": maj,
                    "minor_events": mino,
                    "empty_output": int(m["test_id"] in empty_set),
                })

            key = sub if len(SUBSET_PRIMARY_METRICS[sub]) == 1 else f"{sub}::{dim_name}"
            subset_summaries[key] = {
                "dimension": dim_name,
                "metric": metric_name,
                **summarize_scores(scores),
                "severity_events": {"critical": sub_crit, "major": sub_maj, "minor": sub_min},
                "top_error_kinds": event_totals_by_sub[f"{sub}:{metric_name}"].most_common(10),
                "by_stratum": {st: summarize_scores(vs) for st, vs in sorted(by_stratum.items())},
            }

    summary = {
        "run_id": run_dir.name,
        "pipeline": args.pipeline,
        "scored_utc": now_utc(),
        "scorer": {
            "package": "parse-bench",
            "version": getattr(parse_bench, "__version__", "unknown"),
            "mode": norm_log.get("mode"),
            "next_only": True,
            "reimplemented": False,
        },
        "dataset": {
            "id": "llamaindex/ParseBench-2",
            "version": "v2.11",
            "manifest": str(args.manifest),
            "n_manifest_files": len(manifest_rows),
        },
        "official_next_score": official_next,
        "financial_special_slices": {
            k: summarize_scores(v) for k, v in sorted(special_slices.items())
        },
        "signature_forms_top_events": sig_form_events.most_common(15),
        "per_subset": subset_summaries,
        "empty_output_count": len(empty_set),
        "empty_output_files": sorted(empty_set),
        "caveats": [
            "本套件为 ParseBench-2 (v2.11) 的 1,000 份金融场景分层子集（非全量 4,317 页），"
            "侧重表格（41%）、含签名/勾选框表单（22%）与合同红线修订，与官方全量榜单不直接比绝对值",
            "ParseBench-2 分数与 ParseBench-1 不兼容，不可跨版本直接对比",
            "缺失或空输出页统一按空 Markdown 计入分母（避免跳过失败页导致分数虚高）",
            "按维度与金融专项切面解读结果，重大选型决策应结合两系统逐文件配对检验（parsebench2_compare.py）",
        ],
    }

    summary_path = run_dir / "parsebench2_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    per_file_path = run_dir / "parsebench2_per_file.csv"
    fieldnames = [
        "dimension", "subset", "metric", "test_id", "stratum", "source_doc",
        "has_signature", "n_signature_fields", "has_checkbox", "is_blank_form",
        "has_handwriting", "is_financial_domain", "score",
        "critical_events", "major_events", "minor_events", "empty_output",
    ]
    with per_file_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(per_file_rows)

    print("\n" + "=" * 78)
    print(f"ParseBench-2 金融评测汇总  |  pipeline={args.pipeline}  |  parse-bench=={summary['scorer']['version']}")
    print("=" * 78)
    if official_next:
        ov = official_next.get("next_score")
        print(f"官方 6 维综合 next_score: {ov:.4f}" if ov is not None else "官方 6 维综合 next_score: (部分维度缺失)")
        for dname, dval in (official_next.get("dimensions") or {}).items():
            sc = dval.get("score")
            print(f"  [{dname:10s}] {sc:.4f}" if sc is not None else f"  [{dname:10s}] missing {dval.get('missing_subsets')}")
    print("\n金融专项切片（均含 bootstrap 95% CI）：")
    for k, v in summary["financial_special_slices"].items():
        if v["mean"] is not None:
            print(f"  {k:40s} n={v['n']:3d}  mean={v['mean']:.4f}  ci95={v['ci95']}")
    print(f"\n空输出/缺失文件: {len(empty_set)} 份")
    print(f"-> {summary_path}")
    print(f"-> {per_file_path}")


if __name__ == "__main__":
    main()
