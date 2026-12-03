#!/usr/bin/env python3
"""
ParseBench-2 两系统逐文件配对比较脚本（参考 doc-parser-eval/tools/parsebench_compare.py）

在同一批 1,000 份金融子集上，对系统 A 与系统 B 的 parsebench2_per_file.csv 做逐文件配对比较：
  - 按 6 维度、13 子集、金融专项切片（签名表单、空白防幻觉、勾选框、财报/保险表格、合同红线、手写文本）出数
  - 每组给出配对均值差（A - B）、配对 bootstrap 95% 区间、逐文件胜/负/平、双侧符号检验 p 值
  - 同时提供两种口径：
      both_output（主口径）：仅比两边均非空的文件，把“接口故障”与“解析质量”剥离
      all（参照口径）：失败/空输出按 0 分计入
  - 统计纪律：配对数 n < 20 标注“样本不足，不下结论”；95% CI 跨 0 或 p >= 0.05 标注“未观察到显著差异”

用法:
  python3 tools/parsebench2_compare.py runs/<run_a>/parsebench2_per_file.csv runs/<run_b>/parsebench2_per_file.csv \
      --name-a SystemA --name-b SystemB -o compare_a_vs_b.json
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any


def paired_boot_ci(diffs: list[float], n_boot: int = 3000, seed: int = 20261203) -> list[float] | None:
    if len(diffs) < 2:
        return None
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    return [round(means[int(0.025 * n_boot)], 4), round(means[int(0.975 * n_boot)], 4)]


def sign_test_p(wins: int, losses: int) -> float | None:
    """精确双侧符号检验 p 值（忽略平局）。"""
    n = wins + losses
    if n == 0:
        return None
    k = min(wins, losses)
    # 二项分布下尾累积概率 * 2
    p_tail = sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n)
    return round(min(1.0, 2.0 * p_tail), 6)


def compare_pairs(pairs: list[tuple[float, float]], eps: float = 1e-6) -> dict[str, Any]:
    n = len(pairs)
    if n == 0:
        return {"n": 0, "verdict": "无配对样本"}
    a_vals = [a for a, _ in pairs]
    b_vals = [b for _, b in pairs]
    diffs = [a - b for a, b in pairs]
    wins = sum(1 for d in diffs if d > eps)
    losses = sum(1 for d in diffs if d < -eps)
    ties = n - wins - losses
    mean_a = statistics.fmean(a_vals)
    mean_b = statistics.fmean(b_vals)
    delta = statistics.fmean(diffs)
    ci = paired_boot_ci(diffs)
    p = sign_test_p(wins, losses)

    if n < 20:
        verdict = "样本不足（n<20），不下结论"
    elif ci is None or (ci[0] <= 0 <= ci[1]) or (p is not None and p >= 0.05):
        verdict = "未观察到显著差异"
    else:
        verdict = "A 显著优于 B" if delta > 0 else "B 显著优于 A"

    return {
        "n": n,
        "mean_a": round(mean_a, 4),
        "mean_b": round(mean_b, 4),
        "delta_a_minus_b": round(delta, 4),
        "ci95": ci,
        "wins_a": wins,
        "losses_a": losses,
        "ties": ties,
        "sign_test_p": p,
        "verdict": verdict,
    }


def load_rows(path: Path) -> dict[tuple[str, str, str], dict]:
    out = {}
    with path.open("r", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            key = (r["dimension"], r["subset"], r["test_id"])
            out[key] = r
    return out


def slice_keys(r: dict) -> list[str]:
    keys = [
        f"dim:{r['dimension']}",
        f"subset:{r['subset']}({r['dimension']})",
    ]
    sub = r["subset"]
    if sub in ("forms", "fillable_forms"):
        keys.append("fin:forms_all")
        if r["has_signature"] == "1":
            keys.append("fin:forms_with_signature")
        if r["is_blank_form"] == "1":
            keys.append("fin:forms_blank_hallucination")
        if r["has_checkbox"] == "1":
            keys.append("fin:forms_with_checkbox")
    if sub in ("tables", "financial_tables", "insurance_filing_tables",
               "complex_table_headers", "dense_tables"):
        keys.append("fin:tables_all")
        if r["is_financial_domain"] == "1":
            keys.append("fin:tables_financial_and_insurance")
    if sub == "text" and r["dimension"] == "text" and (r["has_handwriting"] == "1" or r["has_signature"] == "1"):
        keys.append("fin:text_handwriting_and_signature")
    if sub in ("strikeout", "underline"):
        keys.append("fin:contract_redlines")
    if sub == "layout" and (r["is_financial_domain"] == "1" or r["has_signature"] == "1"):
        keys.append("fin:layout_audit_financial_and_signature")
    return keys


def main() -> None:
    ap = argparse.ArgumentParser(description="Paired comparison of two ParseBench-2 runs")
    ap.add_argument("csv_a", help="系统 A 的 parsebench2_per_file.csv")
    ap.add_argument("csv_b", help="系统 B 的 parsebench2_per_file.csv")
    ap.add_argument("--name-a", default="SystemA")
    ap.add_argument("--name-b", default="SystemB")
    ap.add_argument("-o", "--output", default="", help="输出 JSON 报告路径")
    args = ap.parse_args()

    rows_a = load_rows(Path(args.csv_a))
    rows_b = load_rows(Path(args.csv_b))
    common = sorted(set(rows_a) & set(rows_b))

    groups_all: dict[str, list[tuple[float, float]]] = defaultdict(list)
    groups_both: dict[str, list[tuple[float, float]]] = defaultdict(list)

    for k in common:
        ra, rb = rows_a[k], rows_b[k]
        sa, sb = float(ra["score"]), float(rb["score"])
        both_ok = (ra["empty_output"] == "0") and (rb["empty_output"] == "0")
        for gk in slice_keys(ra):
            groups_all[gk].append((sa, sb))
            if both_ok:
                groups_both[gk].append((sa, sb))

    report = {
        "name_a": args.name_a,
        "name_b": args.name_b,
        "paired_rows": len(common),
        "both_output": {gk: compare_pairs(ps) for gk, ps in sorted(groups_both.items())},
        "all_including_empty": {gk: compare_pairs(ps) for gk, ps in sorted(groups_all.items())},
    }

    print(f"\n配对比较：{args.name_a} (A) vs {args.name_b} (B)  |  配对条目={len(common)}")
    print("=" * 98)
    print(f"{'分组':44s} {'n':>4s} {'MeanA':>7s} {'MeanB':>7s} {'A-B':>8s} {'95% CI':>17s} {'W/L/T':>11s}  结论")
    print("-" * 98)
    for gk, v in report["both_output"].items():
        if v["n"] == 0:
            continue
        ci_s = f"[{v['ci95'][0]:+.3f},{v['ci95'][1]:+.3f}]" if v["ci95"] else "-"
        wlt = f"{v['wins_a']}/{v['losses_a']}/{v['ties']}"
        print(
            f"{gk:44s} {v['n']:4d} {v['mean_a']:7.4f} {v['mean_b']:7.4f} "
            f"{v['delta_a_minus_b']:+8.4f} {ci_s:>17s} {wlt:>11s}  {v['verdict']}"
        )

    if args.output:
        Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n-> {args.output}")


if __name__ == "__main__":
    main()
