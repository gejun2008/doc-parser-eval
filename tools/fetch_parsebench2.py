#!/usr/bin/env python3
"""
ParseBench-2 金融场景分层子集（1,000 份页面）抽样与下载脚本

参考 doc-parser-eval/tools/fetch_parsebench.py 的工程口径，适配 ParseBench-2（v2.11，13 个子集 / 6 大维度）
并针对金融机构的典型文档痛点做了专项加权与分层：
  1. 表格优先（410 份 / 41%）：覆盖财报表格、保险精算/费率表（SERFF）、多层合并表头、超高密度数值表与通用表格
  2. 表单与签名/勾选框专项（220 份 / 22%）：100% 纳入 ParseBench-2 全量 165 份含 GT 签名字段（value_type=signature，
     共 312 个签名字段）的表单页 + 空白防幻觉表单 + 勾选框密集表单 + AcroForm 可填表单
  3. 文本与手写/签章专项（100 份 / 10%，同时参评 Text 与 Formatting 维度）：100% 纳入全量 15 份手写/签名文本页
     （含合同手写、DocuSign、法庭签名等）+ OCR/密集/多栏/多语言分层
  4. 合同修订与层级格式（100 份 / 10%）：财报标题层级（headings）+ 合同修订删除线（strikeout）+ 合同修订下划线
     （underline），并保留 hard-negative 样本防止解析器误判装饰线/超链接
  5. 视觉定位 / 合规可审计（90 份 / 9%）：优先纳入含签名、财报、AcroForm、手写、红线修订与叠层扫描件的 bbox 溯源页
  6. 金融与宏观图表（80 份 / 8%）：按 exact / need_estimate / 3d_chart 分层，覆盖完整图表数据表 GT

关键设计原则：
  - 13 个官方子集全部覆盖，确保官方 `parse-bench evaluation run --next=... --next_only` 能够无缺口输出
    全 6 维与综合 `_next_score.json`
  - 钉死 Hugging Face revision（v2.11）与固定随机种子，任何人重跑得到完全一致的 1,000 份样本
  - 同一来源文档设页数上限（cap_per_source）并轮转抽样，避免少数长文档占满配额
  - GT 文件（*.test.json、*.md）直接从 HF 原样拉取，不二次改写，避免口径漂移

产物目录（data/parsebench2/subset/ 可直接供官方 parse-bench --dataset parsebench-2 --input_dir 使用）:
  data/parsebench2/subset/<subset>/*.{pdf,jpg}     测试页原件
  data/parsebench2/subset/<subset>/*.test.json     官方 GT 规则与答案
  data/parsebench2/subset/<subset>/*.md            官方参考 Markdown（text 等存在独立 md 的子集）
  data/parsebench2/subset/<subset>.jsonl           过滤后的 13 个子集索引
  data/parsebench2/manifest.csv                    1,000 份样本清单（维度、子集、分层、签名/勾选框/金融标记、sha256）
  data/parsebench2/subset_meta.json                版本、seed、配额、各分层与专项统计

用法:
  python3 tools/fetch_parsebench2.py --dry-run     # 只打印 1,000 份分层抽样统计，不下载文件
  python3 tools/fetch_parsebench2.py --workers 12  # 下载全部 1,000 份测试集与 GT
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

DATASET_ID = "llamaindex/ParseBench-2"
DATASET_VERSION = "v2.11"
REV = "1eb046be709727ed0bbd6f8e0f343049123aec60"  # v2.11 (2026-11-27), pinned
BASE_URL = f"https://huggingface.co/datasets/{DATASET_ID}/resolve/{REV}"

ROOT = Path("data/parsebench2")
RAW_INDEX = ROOT / "raw_index"
SUBSET_DIR = ROOT / "subset"
SEED = 20261203

# 13 个官方子集 -> 所属 ParseBench-2 维度
SUBSET_DIMENSION: dict[str, str] = {
    "tables": "tables",
    "financial_tables": "tables",
    "insurance_filing_tables": "tables",
    "complex_table_headers": "tables",
    "dense_tables": "tables",
    "forms": "forms",
    "fillable_forms": "forms",
    "text": "text",
    "headings": "formatting",
    "strikeout": "formatting",
    "underline": "formatting",
    "layout": "layout",
    "charts": "charts",
}

ALL_SUBSETS = list(SUBSET_DIMENSION.keys())

# 金融场景 1,000 份配额：(quota, cap_per_source)
# 合计：Tables 410 + Forms 220 + Text 100 + Formatting(targeted) 100 + Layout 90 + Charts 80 = 1,000
QUOTA: dict[str, tuple[int, int]] = {
    # --- Tables (410) ---
    "financial_tables": (130, 2),
    "insurance_filing_tables": (70, 2),
    "complex_table_headers": (70, 2),
    "dense_tables": (70, 2),
    "tables": (70, 2),
    # --- Forms + Signatures + Checkboxes (220) ---
    "forms": (160, 2),
    "fillable_forms": (60, 2),
    # --- Text (100, 同时参评 Text + Formatting) ---
    "text": (100, 1),
    # --- Formatting targeted: 财报层级 & 合同红线修订 (100) ---
    "headings": (30, 2),
    "strikeout": (35, 2),
    "underline": (35, 2),
    # --- Layout / Visual Grounding: 合规可审计溯源 (90) ---
    "layout": (90, 2),
    # --- Charts: 金融与宏观数据图表 (80) ---
    "charts": (80, 2),
}

assert sum(q for q, _ in QUOTA.values()) == 1000, "Total quota must equal 1000"

FIN_RE = re.compile(
    r"10-?k|10-?q|def.?14a|proxy|annual.?report|urd|integrated.?report|accounts|"
    r"earnings|financ|bank|insur|serff|tax|irs|w-?2|w-?4|w-?9|1040|1099|t1\b|"
    r"credit|loan|mortgag|invest|fund|securit|audit|balance.?sheet|income|"
    r"cash.?flow|payroll|invoice|claim|policy|annuit|actuar|underwrit|"
    r"beneficiar|deposit|wire|transfer|kyc|aml|compliance|disclosure|prospectus|"
    r"capital|equity|asset|treasury|derivativ|offering|pension|superannuation",
    re.I,
)
SIG_TEXT_RE = re.compile(r"signat|docusign|signed|handwrit", re.I)


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def source_doc(row: dict, meta: dict) -> str:
    """提取去页码后的来源文档标识，用于单文档抽样上限控制。"""
    for key in ("source_pdf_sha256", "source_sha256", "source_filename", "source_pdf", "original_filename"):
        val = meta.get(key)
        if val and isinstance(val, str):
            stem = val.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            return re.sub(r"(_p|_page|_pg|__p)\d+$", "", stem)
    doc = row["document"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
    # forms 形如 filled__us--01_foo--p2__typed
    if "--" in doc:
        parts = doc.split("__")
        if len(parts) >= 2:
            return re.sub(r"--p\d+$", "", parts[1])
    return re.sub(r"(_p|_page|_pg|__p)\d+$", "", doc)


def parse_row_features(subset: str, row: dict) -> dict:
    """解析单页规则与元数据，抽取金融评测关注的特征（签名、勾选框、空白表单、手写、领域倾向等）。"""
    raw_rules = row.get("test_rules")
    rules = json.loads(raw_rules) if isinstance(raw_rules, str) and raw_rules else (raw_rules or [])
    if isinstance(rules, dict):
        rules = [rules]
    raw_meta = row.get("metadata")
    meta = json.loads(raw_meta) if isinstance(raw_meta, str) and raw_meta else (raw_meta or {})
    if not isinstance(meta, dict):
        meta = {}

    tags = list(row.get("tags") or [])
    doc = row["document"]
    src = source_doc(row, meta)

    n_sig_fields = 0
    has_checkbox = False
    is_blank_form = ("blank" in tags) or ("form_bench_v06:blank" in tags)
    has_sig = False
    has_handwriting = ("handwritting" in tags) or ("handwritting" in doc.lower()) or (
        meta.get("doc_category") == "handwritting"
    )

    if subset in ("forms", "fillable_forms"):
        for r in rules:
            if not isinstance(r, dict):
                continue
            vt = r.get("value_type")
            if vt == "signature":
                n_sig_fields += 1
                has_sig = True
            elif vt == "checkbox":
                has_checkbox = True
    elif subset == "text":
        name_l = doc.lower()
        if "signature" in name_l or "docusign" in name_l or "handwritting" in name_l:
            has_sig = ("signature" in name_l) or ("docusign" in name_l)
    elif subset == "layout":
        rules_str = raw_rules if isinstance(raw_rules, str) else json.dumps(rules)
        if "signature" in rules_str.lower() or SIG_TEXT_RE.search(doc):
            has_sig = True

    is_fin = subset in ("financial_tables", "insurance_filing_tables") or bool(
        FIN_RE.search(doc) or FIN_RE.search(str(meta.get("source_filename", "")))
        or FIN_RE.search(str(meta.get("original_filename", "")))
        or meta.get("cohort") == "financial"
        or meta.get("doc_category") in ("financial_reports", "finance", "acroforms", "redlines")
    )

    return {
        "row": row,
        "meta": meta,
        "tags": tags,
        "n_rules": len(rules),
        "source_doc": src,
        "has_signature": has_sig,
        "n_signature_fields": n_sig_fields,
        "has_checkbox": has_checkbox,
        "is_blank_form": is_blank_form,
        "has_handwriting": has_handwriting,
        "is_financial_domain": is_fin,
        "has_separate_md": (subset == "text") or (subset == "underline" and bool(row.get("expected_markdown"))),
    }


def stratum_of(subset: str, feat: dict) -> str:
    """为每个子集定义有业务解释力的分层键。"""
    doc = feat["row"]["document"]
    tags = set(feat["tags"])
    meta = feat["meta"]

    if subset == "financial_tables":
        return "fin_10k_ar" if re.search(r"10-?k|annual|ar\d|report", doc, re.I) else "fin_other"

    if subset == "insurance_filing_tables":
        return "serff_table"

    if subset == "complex_table_headers":
        if "visually_reviewed" in tags:
            return "visually_reviewed"
        if "auto_mined" in tags:
            return "auto_mined"
        return "other"

    if subset == "dense_tables":
        if "gt_reviewed" in tags:
            return "gt_reviewed"
        sc = str(meta.get("shape_class") or "other")
        if "numeric" in sc and "landscape" in sc:
            return "numeric_landscape"
        if "numeric" in sc:
            return "numeric_portrait"
        if "mixed" in sc:
            return "mixed"
        return "text_other"

    if subset == "tables":
        return "fin_enterprise" if feat["is_financial_domain"] else "general"

    if subset == "forms":
        if feat["has_signature"] and feat["is_blank_form"]:
            return "signature_blank"
        if feat["has_signature"]:
            return "signature_filled"
        if feat["is_blank_form"]:
            return "blank_no_sig"
        if feat["has_checkbox"]:
            return "filled_checkbox"
        return "filled_text_only"

    if subset == "fillable_forms":
        if feat["has_signature"]:
            return "acroform_signature"
        if feat["has_checkbox"]:
            return "acroform_checkbox"
        return "acroform_text"

    if subset == "text":
        name = doc.split("/", 1)[-1]
        if feat["has_handwriting"] or feat["has_signature"]:
            return "handwriting_or_signature"
        pref = name.split("__")[0] if "__" in name else "other"
        return pref

    if subset == "headings":
        return str(meta.get("cohort") or "general")

    if subset == "strikeout":
        for t in ("ob-legalqa-redline", "struck-table-content", "inline-redline-deletion",
                  "hard-negative", "legislative-deletion", "non-revision-strikeout"):
            if t in tags:
                return t
        return "other"

    if subset == "underline":
        for t in ("ob-legalqa-redline", "table-or-cell-rule", "tracked-change-underline",
                  "hard-negative", "heading-underline", "emphasis-underline", "hyperlink-decoration"):
            if t in tags:
                return t
        return "other"

    if subset == "layout":
        cat = meta.get("doc_category")
        if feat["has_signature"]:
            return "priority_signature"
        if cat in ("financial_reports", "finance", "acroforms", "handwritting", "redlines", "scanWithTextLayer"):
            return f"priority_{cat}"
        ext = Path(doc).suffix.lower()
        if ext != ".pdf":
            return "image_scan"
        for d in ("hard", "medium", "easy"):
            if d in tags:
                return f"general_{d}"
        return "general_other"

    if subset == "charts":
        if "3d_chart" in tags:
            return "3d_chart"
        if "need_estimate" in tags:
            return "need_estimate"
        return "exact"

    return "default"


# 针对金融与签名/表单/红线场景的显式分层保底配额（未列出的层按剩余总体比例分配）
STRATUM_TARGETS: dict[str, dict[str, int]] = {
    "forms": {
        "signature_blank": 999,    # 全拿（全部含签名的空白表单）
        "signature_filled": 999,   # 全拿（全部含签名的已填表单 -> 合计 121 份全拿）
        "blank_no_sig": 20,        # 保证足够多的空白表单防幻觉测试
    },
    "fillable_forms": {
        "acroform_signature": 999, # 全拿（全部 44 份含签名 AcroForm）
        "acroform_checkbox": 12,
    },
    "text": {
        "handwriting_or_signature": 999,  # 全拿（全部 15 份手写/签章文本）
        "text_ocr": 24,
        "text_multicolumns": 16,
        "text_dense": 10,
    },
    "headings": {
        "financial": 22,
        "general": 8,
    },
    "strikeout": {
        "inline-redline-deletion": 13,
        "struck-table-content": 7,
        "ob-legalqa-redline": 5,
        "hard-negative": 6,
    },
    "underline": {
        "tracked-change-underline": 10,
        "ob-legalqa-redline": 5,
        "table-or-cell-rule": 4,
        "hard-negative": 8,
    },
    "dense_tables": {
        "gt_reviewed": 999,        # 全拿（全部 17 份人工审核 GT）
        "numeric_landscape": 18,
        "numeric_portrait": 20,
    },
    "tables": {
        "fin_enterprise": 48,      # 偏向金融/企业表格
        "general": 22,
    },
    "layout": {
        "priority_signature": 999,
        "priority_financial_reports": 16,
        "priority_finance": 8,
        "priority_acroforms": 12,
        "priority_handwritting": 6,
        "priority_redlines": 5,
        "priority_scanWithTextLayer": 8,
        "image_scan": 8,
    },
    "charts": {
        "exact": 32,
        "need_estimate": 36,
        "3d_chart": 12,
    },
}


def download_bytes(url: str, retries: int = 3, timeout: int = 180) -> bytes:
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "parsebench2-fin-eval/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as e:  # noqa: BLE001
            last_err = e
            if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                raise
            time.sleep(1.5 * (attempt + 1))
    assert last_err is not None
    raise last_err


def ensure_raw_indexes(workers: int = 6) -> None:
    RAW_INDEX.mkdir(parents=True, exist_ok=True)
    missing = [s for s in ALL_SUBSETS if not (RAW_INDEX / f"{s}.jsonl").exists()]
    if not missing:
        return
    print(f"拉取 {len(missing)} 个全量索引 jsonl（HF {DATASET_ID}@{REV[:12]}）...", flush=True)

    def _get(name: str):
        dst = RAW_INDEX / f"{name}.jsonl"
        data = download_bytes(f"{BASE_URL}/{name}.jsonl", timeout=300)
        tmp = dst.with_suffix(".jsonl.tmp")
        tmp.write_bytes(data)
        tmp.rename(dst)
        return name, len(data)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        for name, sz in ex.map(_get, missing):
            print(f"  index {name:26s} {sz/1024/1024:6.2f} MB", flush=True)


def allocate_strata(by_stratum: dict[str, list[dict]], quota: int, subset: str) -> dict[str, int]:
    """按保底目标 + 剩余比例分配各层名额，总和严格等于 quota。"""
    targets = STRATUM_TARGETS.get(subset, {})
    alloc: dict[str, int] = {}
    remaining = quota

    # 第一轮：满足显式保底目标（优先小层/专项层）
    for st, want in targets.items():
        if st not in by_stratum:
            continue
        take = min(want, len(by_stratum[st]), remaining)
        alloc[st] = take
        remaining -= take

    # 第二轮：其余层按总体比例分配剩余名额
    other_strata = [st for st in sorted(by_stratum) if st not in alloc]
    if remaining > 0 and other_strata:
        # 小层至少尽量给 2 份
        pop_total = sum(len(by_stratum[st]) for st in other_strata)
        fracs = []
        for st in other_strata:
            exact = remaining * len(by_stratum[st]) / pop_total
            base = min(len(by_stratum[st]), int(exact))
            alloc[st] = base
            fracs.append((exact - base, st))
        rem2 = remaining - sum(alloc[st] for st in other_strata)
        for _, st in sorted(fracs, reverse=True):
            if rem2 <= 0:
                break
            if alloc[st] < len(by_stratum[st]):
                alloc[st] += 1
                rem2 -= 1
        remaining = rem2

    # 第三轮：若仍有余量，向所有未满的层补足（按可补容量降序）
    while remaining > 0:
        progressed = False
        for st in sorted(by_stratum, key=lambda s: len(by_stratum[s]) - alloc.get(s, 0), reverse=True):
            if remaining <= 0:
                break
            if alloc.get(st, 0) < len(by_stratum[st]):
                alloc[st] = alloc.get(st, 0) + 1
                remaining -= 1
                progressed = True
        if not progressed:
            break

    return alloc


def pick_subset(subset: str, items: list[dict], quota: int, cap: int, seed: int) -> tuple[list[tuple[dict, str]], dict]:
    """在一个子集内按分层 + 来源文档轮转上限抽样。"""
    by_stratum: dict[str, list[dict]] = defaultdict(list)
    for feat in items:
        st = stratum_of(subset, feat)
        by_stratum[st].append(feat)

    alloc = allocate_strata(by_stratum, quota, subset)
    used_per_src: Counter[str] = Counter()
    chosen: list[tuple[dict, str]] = []
    chosen_docs: set[str] = set()

    # 优先抽显式指定保底的层（保证签名/手写/财报专项不被 cap 挤掉）
    priority_order = list(STRATUM_TARGETS.get(subset, {}).keys())
    strata_order = [s for s in priority_order if s in by_stratum] + [
        s for s in sorted(by_stratum) if s not in priority_order
    ]

    for st in strata_order:
        want = alloc.get(st, 0)
        if want <= 0:
            continue
        rng = random.Random(f"{seed}:{subset}:{st}")
        cands = sorted(by_stratum[st], key=lambda x: x["row"]["document"])
        # 在分层内略微优先金融关键词命中的样本（不破坏随机性与来源多样性）
        by_src: dict[str, list[dict]] = defaultdict(list)
        for feat in cands:
            by_src[feat["source_doc"]].append(feat)
        for src_list in by_src.values():
            rng.shuffle(src_list)

        # 按来源文档轮转抽取，保证来源多样性
        order: list[dict] = []
        src_keys = sorted(by_src.keys())
        # 金融相关来源优先排前，同组内随机打乱
        fin_srcs = [s for s in src_keys if any(f["is_financial_domain"] for f in by_src[s])]
        non_fin_srcs = [s for s in src_keys if s not in set(fin_srcs)]
        rng.shuffle(fin_srcs)
        rng.shuffle(non_fin_srcs)
        rotated_srcs = fin_srcs + non_fin_srcs

        while any(by_src.values()):
            for src in rotated_srcs:
                if by_src[src]:
                    order.append(by_src[src].pop(0))

        # 签名/手写全拿层放宽 cap（避免漏掉同一文档第 3 页签名）
        is_must_take = STRATUM_TARGETS.get(subset, {}).get(st, 0) >= 999
        eff_cap = 99 if is_must_take else cap
        taken = 0
        for feat in order:
            if taken >= want:
                break
            doc = feat["row"]["document"]
            if doc in chosen_docs:
                continue
            if used_per_src[feat["source_doc"]] >= eff_cap:
                continue
            chosen.append((feat, st))
            chosen_docs.add(doc)
            used_per_src[feat["source_doc"]] += 1
            taken += 1

        # 如果因 cap 限制未抽满，放宽一格补齐
        if taken < want:
            for feat in order:
                if taken >= want:
                    break
                doc = feat["row"]["document"]
                if doc in chosen_docs:
                    continue
                chosen.append((feat, st))
                chosen_docs.add(doc)
                used_per_src[feat["source_doc"]] += 1
                taken += 1

    # 如果总计仍因某层 cap 略少于 quota，从未抽中池按来源最少优先补足
    if len(chosen) < quota:
        rng = random.Random(f"{seed}:{subset}:topup")
        rem = [f for f in items if f["row"]["document"] not in chosen_docs]
        rng.shuffle(rem)
        rem.sort(key=lambda f: (used_per_src[f["source_doc"]], not f["is_financial_domain"], f["row"]["document"]))
        for feat in rem:
            if len(chosen) >= quota:
                break
            st = stratum_of(subset, feat)
            chosen.append((feat, st))
            chosen_docs.add(feat["row"]["document"])
            used_per_src[feat["source_doc"]] += 1

    got = Counter(st for _, st in chosen)
    meta_report = {
        "dimension": SUBSET_DIMENSION[subset],
        "population": len(items),
        "quota": quota,
        "cap_per_source": cap,
        "picked": len(chosen),
        "source_docs": len({f["source_doc"] for f, _ in chosen}),
        "signature_pages": sum(1 for f, _ in chosen if f["has_signature"]),
        "signature_fields": sum(f["n_signature_fields"] for f, _ in chosen),
        "checkbox_pages": sum(1 for f, _ in chosen if f["has_checkbox"]),
        "blank_form_pages": sum(1 for f, _ in chosen if f["is_blank_form"]),
        "handwriting_pages": sum(1 for f, _ in chosen if f["has_handwriting"]),
        "financial_domain_pages": sum(1 for f, _ in chosen if f["is_financial_domain"]),
        "strata": {
            st: {"population": len(by_stratum[st]), "alloc": alloc.get(st, 0), "picked": got.get(st, 0)}
            for st in sorted(by_stratum)
        },
    }
    return chosen, meta_report


def download_case(task: tuple[str, dict]) -> tuple[str, int, str, str, list[str]]:
    """下载单页测试文件 + 官方 *.test.json + （如有）*.md。"""
    subset, feat = task
    doc_rel = feat["row"]["document"]          # e.g. "forms/filled__foo.pdf"
    stem_rel = doc_rel.rsplit(".", 1)[0]       # e.g. "forms/filled__foo"

    doc_dst = SUBSET_DIR / doc_rel
    gt_rel = f"{stem_rel}.test.json"
    gt_dst = SUBSET_DIR / gt_rel

    downloaded_parts = []
    # 1. 下载原件（PDF / JPG）
    if doc_dst.exists() and doc_dst.stat().st_size > 0:
        doc_bytes = doc_dst.read_bytes()
        status = "cached"
    else:
        doc_dst.parent.mkdir(parents=True, exist_ok=True)
        doc_bytes = download_bytes(f"{BASE_URL}/{quote(doc_rel)}")
        doc_dst.write_bytes(doc_bytes)
        status = "downloaded"
        downloaded_parts.append(doc_rel)

    # 2. 下载官方 GT sidecar (*.test.json)
    if not (gt_dst.exists() and gt_dst.stat().st_size > 0):
        gt_dst.parent.mkdir(parents=True, exist_ok=True)
        gt_bytes = download_bytes(f"{BASE_URL}/{quote(gt_rel)}")
        gt_dst.write_bytes(gt_bytes)
        downloaded_parts.append(gt_rel)

    # 3. 如有独立参考 Markdown (*.md)，同步原样拉取
    if feat["has_separate_md"]:
        md_rel = f"{stem_rel}.md"
        md_dst = SUBSET_DIR / md_rel
        if not (md_dst.exists() and md_dst.stat().st_size > 0):
            try:
                md_bytes = download_bytes(f"{BASE_URL}/{quote(md_rel)}")
                md_dst.write_bytes(md_bytes)
                downloaded_parts.append(md_rel)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise

    sha16 = hashlib.sha256(doc_bytes).hexdigest()[:16]
    return doc_rel, len(doc_bytes), sha16, status, downloaded_parts


def main() -> None:
    ap = argparse.ArgumentParser(description="Fetch 1,000-page financial-services ParseBench-2 suite")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--dry-run", action="store_true", help="只打印分层抽样结果，不下载文件")
    args = ap.parse_args()

    ensure_raw_indexes(workers=min(args.workers, 6))

    all_chosen: list[tuple[str, dict, str]] = []
    per_subset_report: dict[str, dict] = {}
    dim_totals: Counter[str] = Counter()

    print(f"\nParseBench-2 ({DATASET_VERSION} @ {REV[:12]}) 金融场景 1,000 份分层抽样（seed={args.seed}）:")
    print("-" * 100)
    for subset in ALL_SUBSETS:
        quota, cap = QUOTA[subset]
        items = []
        with (RAW_INDEX / f"{subset}.jsonl").open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    items.append(parse_row_features(subset, json.loads(line)))
        picked, rep = pick_subset(subset, items, quota, cap, args.seed)
        per_subset_report[subset] = rep
        dim_totals[SUBSET_DIMENSION[subset]] += len(picked)
        for feat, st in picked:
            all_chosen.append((subset, feat, st))
        st_str = "  ".join(f"{k}={v['picked']}/{v['population']}" for k, v in rep["strata"].items())
        print(
            f"{subset:24s} [{rep['dimension']:10s}] {rep['picked']:3d}/{rep['population']:4d} "
            f"(src={rep['source_docs']:3d}, sig={rep['signature_pages']:3d}, cb={rep['checkbox_pages']:3d}, "
            f"fin={rep['financial_domain_pages']:3d}) | {st_str}"
        )

    tot_sig_pages = sum(1 for _, f, _ in all_chosen if f["has_signature"])
    tot_sig_fields = sum(f["n_signature_fields"] for _, f, _ in all_chosen)
    tot_cb_pages = sum(1 for _, f, _ in all_chosen if f["has_checkbox"])
    tot_blank_pages = sum(1 for _, f, _ in all_chosen if f["is_blank_form"])
    tot_hw_pages = sum(1 for _, f, _ in all_chosen if f["has_handwriting"])
    tot_fin_pages = sum(1 for _, f, _ in all_chosen if f["is_financial_domain"])

    print("-" * 100)
    print(f"合计: {len(all_chosen)} 份页面  |  按维度: {dict(dim_totals)}")
    print(
        f"金融专项覆盖: 含签名页={tot_sig_pages} (其中表单签名字段={tot_sig_fields})  "
        f"含勾选框页={tot_cb_pages}  空白表单防幻觉={tot_blank_pages}  "
        f"手写页={tot_hw_pages}  金融/监管特征页={tot_fin_pages}"
    )

    if args.dry_run:
        return

    SUBSET_DIR.mkdir(parents=True, exist_ok=True)
    print(f"\n开始并发下载（workers={args.workers}）：每份含原件 + .test.json GT（+ 独立 .md）...", flush=True)
    t0 = time.perf_counter()
    results: dict[str, tuple[int, str, str]] = {}
    done = 0
    total = len(all_chosen)
    tasks = [(sub, feat) for sub, feat, _ in all_chosen]

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for doc_rel, sz, sha16, status, _ in ex.map(download_case, tasks):
            results[doc_rel] = (sz, sha16, status)
            done += 1
            if done % 100 == 0 or done == total:
                elapsed = time.perf_counter() - t0
                print(f"  [{done:4d}/{total}] {elapsed:5.1f}s  最新: {doc_rel} ({status})", flush=True)

    # 写出过滤后的 13 个子集 jsonl（方便直接浏览或加载）
    by_sub_rows: dict[str, list[dict]] = defaultdict(list)
    for sub, feat, _ in all_chosen:
        by_sub_rows[sub].append(feat["row"])
    n_rules_by_sub: dict[str, int] = {}
    for sub in ALL_SUBSETS:
        rows_sorted = sorted(by_sub_rows[sub], key=lambda r: r["document"])
        with (SUBSET_DIR / f"{sub}.jsonl").open("w", encoding="utf-8") as fh:
            for r in rows_sorted:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
        n_rules_by_sub[sub] = sum(
            feat["n_rules"] for s, feat, _ in all_chosen if s == sub
        )

    # 写出 manifest.csv
    manifest_path = ROOT / "manifest.csv"
    with manifest_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow([
            "dimension", "subset", "stratum", "document", "test_id",
            "sha256_16", "bytes", "source_doc",
            "has_signature", "n_signature_fields", "has_checkbox",
            "is_blank_form", "has_handwriting", "is_financial_domain",
            "tags", "n_rules",
        ])
        for sub, feat, st in sorted(all_chosen, key=lambda x: (x[0], x[1]["row"]["document"])):
            doc_rel = feat["row"]["document"]
            stem = doc_rel.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            test_id = f"{sub}/{stem}"
            sz, sha16, _ = results[doc_rel]
            w.writerow([
                SUBSET_DIMENSION[sub], sub, st, doc_rel, test_id,
                sha16, sz, feat["source_doc"],
                int(feat["has_signature"]), feat["n_signature_fields"], int(feat["has_checkbox"]),
                int(feat["is_blank_form"]), int(feat["has_handwriting"]), int(feat["is_financial_domain"]),
                ";".join(sorted(set(feat["tags"]))), feat["n_rules"],
            ])

    # 写出 subset_meta.json
    meta_out = {
        "fetched_utc": now_utc(),
        "dataset": DATASET_ID,
        "dataset_version": DATASET_VERSION,
        "license": "Apache-2.0",
        "hf_revision": REV,
        "min_cli_version": "2.2.4",
        "seed": args.seed,
        "n_files": len(all_chosen),
        "per_dimension_counts": dict(dim_totals),
        "financial_highlights": {
            "tables_total": dim_totals["tables"],
            "forms_total": dim_totals["forms"],
            "signature_pages_total": tot_sig_pages,
            "form_signature_fields_total": tot_sig_fields,
            "checkbox_pages_total": tot_cb_pages,
            "blank_form_pages_total": tot_blank_pages,
            "handwriting_pages_total": tot_hw_pages,
            "financial_domain_pages_total": tot_fin_pages,
        },
        "n_rules_by_subset": n_rules_by_sub,
        "per_subset": per_subset_report,
    }
    (ROOT / "subset_meta.json").write_text(
        json.dumps(meta_out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    wall = time.perf_counter() - t0
    cached = sum(1 for _, _, st in results.values() if st == "cached")
    print(f"\n完成！下载 {len(results) - cached} 份，复用缓存 {cached} 份，耗时 {wall:.1f}s")
    print(f"  测试集 + GT: {SUBSET_DIR.resolve()}")
    print(f"  清单:        {manifest_path.resolve()}")
    print(f"  元数据:      {(ROOT / 'subset_meta.json').resolve()}")


if __name__ == "__main__":
    main()
