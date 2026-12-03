#!/usr/bin/env python3
"""
ParseBench-2 Azure Document Intelligence 基线 Runner（适配 13 个子集 / 1,000 份金融套件）

参考 doc-parser-eval/tools/parsebench_azure_runner.py：
  - 对应官方 pipeline `azure_di_layout`：prebuilt-layout，outputContentFormat=markdown
  - 零自写版面转换规则：网关返回的 analyzeResult 交给官方 Azure SDK `AnalyzeResult(dict)`，
    再由官方 `parse-bench` provider 的 `_convert_result_to_dict()` 和 `normalize()` 转换
  - `analyze()` 是唯一按内部网关差异需要调整的函数（默认实现为 Azure 官方 REST 2024-11-30）
  - 整页原样发送（ParseBench-2 每文件均为单页 PDF/JPG），支持 --resume、--limit、--subsets

用法（需在 tools/vendor/.venv-parsebench2 环境运行）:
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_azure_runner.py --dry-run
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_azure_runner.py --limit 1
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_azure_runner.py --concurrency 4
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_azure_runner.py --resume runs/<run_id>
判分:
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py runs/<run_id> --pipeline azure_di_layout
"""

from __future__ import annotations

import argparse
import csv
import importlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import requests

PIPELINE = "azure_di_layout"
API_VERSION = "2024-11-30"
MODEL_ID = "prebuilt-layout"
CONTENT_TYPE = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
}
SENSITIVE = re.compile(r"auth|cookie|key|token|secret|signature", re.I)
_lock = threading.Lock()


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def slug_of(test_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "__", test_id)


def redact(headers: dict) -> dict:
    return {k: ("<redacted>" if SENSITIVE.search(k) else v) for k, v in (headers or {}).items()}


# ---------------------------------------------------------------------------
# 唯一按网关差异需调整的函数（保持返回 analyzeResult 字典不变即可）
# ---------------------------------------------------------------------------

def analyze(path: Path, timeout: int = 180, poll_s: float = 2.0, max_poll: int = 150) -> tuple[dict | None, dict]:
    ep = (os.environ.get("AZURE_DI_ENDPOINT") or os.environ.get("AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT") or "").rstrip("/")
    key = os.environ.get("AZURE_DI_KEY") or os.environ.get("AZURE_DOCUMENT_INTELLIGENCE_KEY") or ""
    url = (
        f"{ep}/documentintelligence/documentModels/{MODEL_ID}:analyze"
        f"?api-version={API_VERSION}&outputContentFormat=markdown"
    )
    ctype = CONTENT_TYPE.get(path.suffix.lower(), "application/octet-stream")
    ts, t0 = now_utc(), time.perf_counter()
    rec: dict = {"ts_utc": ts, "content_type": ctype, "n_polls": 0}
    try:
        r = requests.post(
            url,
            timeout=timeout,
            data=path.read_bytes(),
            headers={"Ocp-Apim-Subscription-Key": key, "Content-Type": ctype},
        )
        rec.update(status=r.status_code, response_headers=redact(dict(r.headers)))
        if r.status_code != 202:
            rec["error_body"] = r.text[:4000]
            rec["latency_s"] = round(time.perf_counter() - t0, 3)
            return None, rec
        op = r.headers.get("Operation-Location")
        for i in range(max_poll):
            time.sleep(poll_s)
            pr = requests.get(op, timeout=timeout, headers={"Ocp-Apim-Subscription-Key": key})
            rec["n_polls"] = i + 1
            body = pr.json()
            status = body.get("status")
            if status == "succeeded":
                rec["latency_s"] = round(time.perf_counter() - t0, 3)
                return body.get("analyzeResult"), rec
            if status in ("failed", "canceled"):
                rec["error_body"] = json.dumps(body, ensure_ascii=False)[:4000]
                rec["latency_s"] = round(time.perf_counter() - t0, 3)
                return None, rec
        rec["error_body"] = f"poll_timeout after {max_poll} polls"
        rec["latency_s"] = round(time.perf_counter() - t0, 3)
        return None, rec
    except Exception as e:  # noqa: BLE001
        rec["error_body"] = f"{type(e).__name__}: {e}"
        rec["latency_s"] = round(time.perf_counter() - t0, 3)
        return None, rec


def get_official_converter():
    from azure.ai.documentintelligence.models import AnalyzeResult
    from parse_bench.inference.pipelines import get_pipeline
    from parse_bench.inference.providers.registry import _PROVIDER_REGISTRY

    spec = get_pipeline(PIPELINE)
    if spec.provider_name not in _PROVIDER_REGISTRY:
        importlib.import_module(f"parse_bench.inference.providers.parse.{spec.provider_name}")
    cls = _PROVIDER_REGISTRY[spec.provider_name]
    prov = cls.__new__(cls)
    return spec, prov, AnalyzeResult


def process_one(row: dict, cfg: dict) -> tuple[str, dict]:
    sub = row["subset"]
    test_id = row["test_id"]
    stem = test_id.split("/", 1)[1]
    path = cfg["root"] / row["document"]
    raw_record_path = cfg["raw_dir"] / f"{slug_of(test_id)}.json"
    pb_raw_path = cfg["pb_dir"] / sub / PIPELINE / f"{stem}.raw.json"

    if raw_record_path.exists() and pb_raw_path.exists():
        prev = json.loads(raw_record_path.read_text(encoding="utf-8"))
        if prev.get("ok"):
            return "cached", prev

    started = datetime.now(timezone.utc)
    attempts = []
    ar_dict = None
    for attempt in range(cfg["retries"] + 1):
        ar_dict, rec = analyze(path, timeout=cfg["timeout"])
        attempts.append(rec)
        if ar_dict is not None:
            break
        if attempt < cfg["retries"]:
            time.sleep(cfg["backoff"] * (attempt + 1))

    completed = datetime.now(timezone.utc)
    ok = ar_dict is not None
    raw_output: dict = {}
    if ok:
        ar_obj = cfg["AnalyzeResult"](ar_dict)
        raw_output = cfg["prov"]._convert_result_to_dict(ar_obj)

    out_rec = {
        "run_id": cfg["run_id"],
        "subset": sub,
        "test_id": test_id,
        "document": row["document"],
        "ok": ok,
        "n_pages_billed": len(ar_dict.get("pages") or []) if ok else 0,
        "served_model": ar_dict.get("modelId") if ok else None,
        "latency_s": round((completed - started).total_seconds(), 3),
        "attempts": attempts,
    }
    raw_record_path.write_text(json.dumps(out_rec, ensure_ascii=False, indent=2), encoding="utf-8")

    pb_raw_path.parent.mkdir(parents=True, exist_ok=True)
    pb_raw_path.write_text(
        json.dumps(
            {
                "request": {
                    "example_id": test_id,
                    "source_file_path": str(path.resolve()),
                    "product_type": "parse",
                    "schema_override": None,
                    "config_override": None,
                },
                "pipeline": cfg["spec"].model_dump(),
                "pipeline_name": PIPELINE,
                "product_type": "parse",
                "raw_output": raw_output,
                "started_at": started.isoformat(),
                "completed_at": completed.isoformat(),
                "latency_in_ms": int((completed - started).total_seconds() * 1000),
            },
            ensure_ascii=False,
            default=str,
        ),
        encoding="utf-8",
    )
    return ("ok" if ok else "fail"), out_rec


def main() -> None:
    ap = argparse.ArgumentParser(description="ParseBench-2 Azure DI baseline runner")
    ap.add_argument("--manifest", default="data/parsebench2/manifest.csv")
    ap.add_argument("--root", default="data/parsebench2/subset")
    ap.add_argument("--subsets", default="", help="只跑逗号分隔的子集")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--backoff", type=float, default=5.0)
    ap.add_argument("--limit", type=int, default=0, help="每个子集各取前 N 份做管道验证")
    ap.add_argument("--resume", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    rows = list(csv.DictReader(open(args.manifest, encoding="utf-8")))
    if args.subsets:
        want = {s.strip() for s in args.subsets.split(",") if s.strip()}
        rows = [r for r in rows if r["subset"] in want]
    if args.limit:
        per = Counter()
        picked = []
        for r in rows:
            if per[r["subset"]] < args.limit:
                picked.append(r)
                per[r["subset"]] += 1
        rows = picked

    missing = [r["document"] for r in rows if not (Path(args.root) / r["document"]).exists()]
    if missing:
        sys.exit(f"{len(missing)} 份文件不存在，例如 {missing[:3]}")

    print(f"文件 {len(rows)} 份  |  子集分布: {dict(sorted(Counter(r['subset'] for r in rows).items()))}")
    print(f"按公开牌价 $10/1000 页估算：约 ${len(rows) / 1000 * 10:.2f}（以实际合同价为准）")
    if args.dry_run:
        has_ep = bool(os.environ.get("AZURE_DI_ENDPOINT") or os.environ.get("AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT"))
        print("凭证状态:", "已配置" if has_ep else "未配置（设置 AZURE_DI_ENDPOINT / AZURE_DI_KEY 或适配 analyze()）")
        return

    spec, prov, AnalyzeResult = get_official_converter()
    run_dir = (
        Path(args.resume)
        if args.resume
        else Path("runs") / f"parsebench2_azure_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    )
    raw_dir = run_dir / "raw"
    pb_dir = run_dir / "parsebench2"
    raw_dir.mkdir(parents=True, exist_ok=True)
    pb_dir.mkdir(parents=True, exist_ok=True)

    meta = run_dir / "run_meta.json"
    if not meta.exists():
        meta.write_text(
            json.dumps(
                {
                    "run_id": run_dir.name,
                    "started_utc": now_utc(),
                    "system": "azure_di",
                    "pipeline_equivalent": PIPELINE,
                    "model_id": MODEL_ID,
                    "api_version": API_VERSION,
                    "output_content_format": "markdown",
                    "conversion_by_us": False,
                    "manifest": args.manifest,
                    "n_files": len(rows),
                    "concurrency": args.concurrency,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    cfg = {
        "run_id": run_dir.name,
        "raw_dir": raw_dir,
        "pb_dir": pb_dir,
        "root": Path(args.root),
        "timeout": args.timeout,
        "retries": args.retries,
        "backoff": args.backoff,
        "spec": spec,
        "prov": prov,
        "AnalyzeResult": AnalyzeResult,
    }

    counts: Counter[str] = Counter()
    done = [0]
    t0 = time.perf_counter()

    def work(row: dict):
        try:
            state, out = process_one(row, cfg)
        except Exception as e:  # noqa: BLE001
            state, out = "error", {"error": repr(e), "latency_s": 0.0}
        with _lock:
            counts[state] += 1
            done[0] += 1
            print(
                f"{'  ' if state in ('ok', 'cached') else '! '}[{done[0]:4d}/{len(rows)}] "
                f"{row['subset']:23s} {row['test_id'].split('/', 1)[1][:42]:42s} "
                f"{out.get('latency_s', 0):6.1f}s {state}",
                flush=True,
            )

    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        list(ex.map(work, rows))

    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(raw_dir.glob("*.json"))]
    fails = [r for r in recs if not r["ok"]]
    (run_dir / "run_summary.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "finished_utc": now_utc(),
                "wall_s_this_session": round(time.perf_counter() - t0, 1),
                "counts_this_session": dict(counts),
                "n_files_on_disk": len(recs),
                "n_files_ok": len(recs) - len(fails),
                "failed_files": [r["test_id"] for r in fails],
                "pages_billed": sum(r.get("n_pages_billed", 0) for r in recs),
                "served_models": sorted({r["served_model"] for r in recs if r.get("served_model")}),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n完成 {dict(counts)} -> {run_dir}")
    print(
        f"判分命令: tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py "
        f"{run_dir} --pipeline {PIPELINE}"
    )


if __name__ == "__main__":
    main()
