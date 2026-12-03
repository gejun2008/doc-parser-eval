#!/usr/bin/env python3
"""
ParseBench-2 通用文档解析 Runner（支持 OpenAI 兼容 VLM 接口 / 本地 PyMuPDF 基线 / 断点续跑 / 全量落盘）

参考 doc-parser-eval/tools/parsebench_runner.py 的工程规范，适配 ParseBench-2 13 个子集目录结构：
  - 裸 HTTP（requests）调用，响应头自动脱敏，原始响应全量落盘到 runs/<run_id>/raw/
  - 支持 --resume 断点续跑（只重跑未成功的文件）
  - 支持 --limit N 按子集各抽前 N 份做管道验证
  - 支持 --subsets 仅跑指定子集（如 forms,fillable_forms,financial_tables）
  - 失败页显式落盘空结果（防止官方判分器忽略缺失页导致分数虚高）
  - 内置两种运行模式：
      1) openai_vlm（默认）：任意 OpenAI-compatible 多模态模型接口（300 DPI 渲染 PDF 为 PNG）
      2) local_pymupdf：零成本本地文本层基线（PyMuPDF4LLM / PyMuPDF），用于快速管道验证与纯文本层对照

产物结构（可直接交给 tools/parsebench2_score.py 判分）:
  runs/<run_id>/raw/<subset>__<stem>.json                          原始调用记录
  runs/<run_id>/markdown/<subset>/<stem>.md                        纯 Markdown 输出
  runs/<run_id>/parsebench2/<subset>/<pipeline>/<stem>.result.json 官方 ParseBench-2 InferenceResult
  runs/<run_id>/run_meta.json, run_summary.json

用法:
  # 1. 本地基线快速冒烟（每个子集 2 份，共 26 份，无需任何 API Key）
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_runner.py --mode local_pymupdf --limit 2

  # 2. 调用 OpenAI 兼容多模态模型（需在 .env 中设置 PARSER_API_URL / PARSER_API_KEY / PARSER_MODEL）
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_runner.py --mode openai_vlm --pipeline my_vlm --concurrency 4
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_runner.py --mode openai_vlm --pipeline my_vlm --resume runs/<run_id>

  # 3. 官方 ParseBench-2 判分
  tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py runs/<run_id> --pipeline <pipeline> --ready-results
"""

from __future__ import annotations

import argparse
import base64
import csv
import io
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

DEFAULT_PROMPT = (
    "Convert this document page into clean, faithful Markdown. "
    "Preserve all numbers, dates, units, table headers and merged cell relationships, "
    "form field labels and values (leave genuinely blank fields empty — never invent values), "
    "checkbox states using [x] / [ ], handwritten text and signatures (mark signed lines clearly; "
    "do not claim a signature on an unsigned line), headings hierarchy, strikethrough (~~text~~), "
    "and underline (<u>text</u>). Output Markdown only without commentary."
)

SENSITIVE = re.compile(r"auth|cookie|key|token|secret|signature", re.I)
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
_lock = threading.Lock()


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def redact(headers: dict) -> dict:
    return {k: ("<redacted>" if SENSITIVE.search(k) else v) for k, v in (headers or {}).items()}


def slug_of(test_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "__", test_id)


def render_page_png(path: Path, dpi: int = 300, max_edge: int = 2400) -> bytes:
    """将单页 PDF 或图片渲染为 PNG 字节。"""
    from PIL import Image

    if path.suffix.lower() in IMAGE_EXT:
        img = Image.open(path).convert("RGB")
    else:
        import fitz

        doc = fitz.open(str(path))
        try:
            page = doc[0]
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        finally:
            doc.close()

    if max(img.size) > max_edge:
        scale = max_edge / max(img.size)
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def run_local_pymupdf(path: Path) -> tuple[bool, str, dict]:
    """零 API 成本本地文本层基线（仅提取 PDF 原生文本/表格，图片页返回空）。"""
    t0 = time.perf_counter()
    if path.suffix.lower() in IMAGE_EXT:
        return True, "", {"engine": "pymupdf", "note": "image_input_no_text_layer", "latency_s": 0.0}
    try:
        import pymupdf4llm

        md = pymupdf4llm.to_markdown(str(path))
        lat = round(time.perf_counter() - t0, 3)
        return True, md or "", {"engine": "pymupdf4llm", "latency_s": lat}
    except Exception:
        try:
            import fitz

            doc = fitz.open(str(path))
            try:
                md = "\n\n".join(p.get_text("text") for p in doc)
            finally:
                doc.close()
            lat = round(time.perf_counter() - t0, 3)
            return True, md or "", {"engine": "pymupdf_text", "latency_s": lat}
        except Exception as e:  # noqa: BLE001
            lat = round(time.perf_counter() - t0, 3)
            return False, "", {"engine": "pymupdf", "error": repr(e), "latency_s": lat}


def run_openai_vlm(
    path: Path,
    api_url: str,
    api_key: str,
    model: str,
    prompt: str,
    dpi: int = 300,
    max_tokens: int = 16384,
    timeout: int = 180,
) -> tuple[bool, str, dict]:
    """裸 HTTP 调用 OpenAI-compatible chat/completions 多模态端点。"""
    t0 = time.perf_counter()
    png_bytes = render_page_png(path, dpi=dpi)
    b64 = base64.b64encode(png_bytes).decode("ascii")
    payload = {
        "model": model,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    rec: dict = {"ts_utc": now_utc(), "model_requested": model, "png_bytes": len(png_bytes)}
    try:
        resp = requests.post(api_url, headers=headers, json=payload, timeout=timeout)
        rec["status"] = resp.status_code
        rec["response_headers"] = redact(dict(resp.headers))
        rec["latency_s"] = round(time.perf_counter() - t0, 3)
        if resp.status_code != 200:
            rec["error_body"] = resp.text[:4000]
            return False, "", rec
        body = resp.json()
        choice = (body.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        if isinstance(content, list):
            content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
        rec["served_model"] = body.get("model")
        rec["finish_reason"] = choice.get("finish_reason")
        rec["usage"] = body.get("usage")
        return True, str(content), rec
    except Exception as e:  # noqa: BLE001
        rec["latency_s"] = round(time.perf_counter() - t0, 3)
        rec["error"] = f"{type(e).__name__}: {e}"
        return False, "", rec


def write_inference_result(
    res_path: Path,
    test_id: str,
    source_file_path: Path,
    pipeline_name: str,
    markdown: str,
    started: datetime,
    completed: datetime,
    raw_ref: dict,
) -> None:
    """写出完全兼容官方 parse-bench v2.2.4 的 InferenceResult JSON。"""
    res_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "request": {
            "example_id": test_id,
            "source_file_path": str(source_file_path.resolve()),
            "product_type": "parse",
            "schema_override": None,
            "config_override": None,
        },
        "pipeline_name": pipeline_name,
        "product_type": "parse",
        "raw_output": raw_ref,
        "output": {
            "task_type": "parse",
            "example_id": test_id,
            "pipeline_name": pipeline_name,
            "pages": [],
            "layout_pages": [],
            "markdown": markdown,
        },
        "started_at": started.isoformat(),
        "completed_at": completed.isoformat(),
        "latency_in_ms": int((completed - started).total_seconds() * 1000),
    }
    res_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def process_one(row: dict, cfg: dict) -> tuple[str, dict]:
    sub = row["subset"]
    test_id = row["test_id"]
    stem = test_id.split("/", 1)[1]
    doc_path = cfg["root"] / row["document"]
    raw_path = cfg["raw_dir"] / f"{slug_of(test_id)}.json"
    md_path = cfg["md_dir"] / sub / f"{stem}.md"
    res_path = cfg["pb_dir"] / sub / cfg["pipeline"] / f"{stem}.result.json"

    if raw_path.exists() and res_path.exists():
        prev = json.loads(raw_path.read_text(encoding="utf-8"))
        if prev.get("ok"):
            return "cached", prev

    started = datetime.now(timezone.utc)
    attempts = []
    ok, md = False, ""

    for attempt in range(cfg["retries"] + 1):
        if cfg["mode"] == "local_pymupdf":
            ok, md, rec = run_local_pymupdf(doc_path)
        else:
            ok, md, rec = run_openai_vlm(
                doc_path,
                api_url=cfg["api_url"],
                api_key=cfg["api_key"],
                model=cfg["model"],
                prompt=cfg["prompt"],
                dpi=cfg["dpi"],
                max_tokens=cfg["max_tokens"],
                timeout=cfg["timeout"],
            )
        attempts.append(rec)
        if ok:
            break
        if attempt < cfg["retries"]:
            time.sleep(cfg["backoff"] * (attempt + 1))

    completed = datetime.now(timezone.utc)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(md, encoding="utf-8")

    record = {
        "run_id": cfg["run_id"],
        "subset": sub,
        "test_id": test_id,
        "document": row["document"],
        "mode": cfg["mode"],
        "pipeline": cfg["pipeline"],
        "ok": ok,
        "markdown_chars": len(md),
        "latency_s": round((completed - started).total_seconds(), 3),
        "attempts": attempts,
    }
    raw_path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    write_inference_result(
        res_path=res_path,
        test_id=test_id,
        source_file_path=doc_path,
        pipeline_name=cfg["pipeline"],
        markdown=md if ok else "",
        started=started,
        completed=completed,
        raw_ref={"raw_record": str(raw_path), "ok": ok},
    )
    return ("ok" if ok else "fail"), record


def main() -> None:
    ap = argparse.ArgumentParser(description="ParseBench-2 generic runner (OpenAI VLM / local PyMuPDF)")
    ap.add_argument("--mode", choices=["openai_vlm", "local_pymupdf"], default="openai_vlm")
    ap.add_argument("--pipeline", default="", help="pipeline 名称（默认随 mode 自动命名）")
    ap.add_argument("--manifest", default="data/parsebench2/manifest.csv")
    ap.add_argument("--root", default="data/parsebench2/subset")
    ap.add_argument("--subsets", default="", help="只跑逗号分隔的子集，如 forms,financial_tables")
    ap.add_argument("--limit", type=int, default=0, help="每个子集各取前 N 份用于管道验证")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--dpi", type=int, default=300)
    ap.add_argument("--max-tokens", type=int, default=16384)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--backoff", type=float, default=4.0)
    ap.add_argument("--resume", default="", help="已有 run 目录，断点续跑")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.concurrency > 16:
        sys.exit("并发上限为 16，避免打爆端点或触发限流")

    pipeline = args.pipeline or ("pymupdf_local" if args.mode == "local_pymupdf" else "openai_compat_vlm")
    api_url = os.environ.get("PARSER_API_URL", "")
    api_key = os.environ.get("PARSER_API_KEY", "")
    model = os.environ.get("PARSER_MODEL", "")

    if args.mode == "openai_vlm" and not args.dry_run and (not api_url or not model):
        sys.exit("openai_vlm 模式需要环境变量 PARSER_API_URL 和 PARSER_MODEL（以及可选 PARSER_API_KEY）")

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
        sys.exit(f"{len(missing)} 份测试文件不存在（请先运行 tools/fetch_parsebench2.py），例如: {missing[:3]}")

    print(f"计划运行 {len(rows)} 份（mode={args.mode}, pipeline={pipeline}）")
    print("按子集:", dict(sorted(Counter(r["subset"] for r in rows).items())))
    if args.dry_run:
        return

    run_dir = (
        Path(args.resume)
        if args.resume
        else Path("runs") / f"parsebench2_{pipeline}_{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    )
    raw_dir = run_dir / "raw"
    md_dir = run_dir / "markdown"
    pb_dir = run_dir / "parsebench2"
    raw_dir.mkdir(parents=True, exist_ok=True)
    md_dir.mkdir(parents=True, exist_ok=True)
    pb_dir.mkdir(parents=True, exist_ok=True)

    meta_path = run_dir / "run_meta.json"
    if not meta_path.exists():
        meta_path.write_text(
            json.dumps(
                {
                    "run_id": run_dir.name,
                    "started_utc": now_utc(),
                    "mode": args.mode,
                    "pipeline": pipeline,
                    "model_requested": model or None,
                    "dpi": args.dpi,
                    "max_tokens": args.max_tokens,
                    "manifest": args.manifest,
                    "root": args.root,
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
        "mode": args.mode,
        "pipeline": pipeline,
        "api_url": api_url,
        "api_key": api_key,
        "model": model,
        "prompt": DEFAULT_PROMPT,
        "dpi": args.dpi,
        "max_tokens": args.max_tokens,
        "timeout": args.timeout,
        "retries": args.retries,
        "backoff": args.backoff,
        "root": Path(args.root),
        "raw_dir": raw_dir,
        "md_dir": md_dir,
        "pb_dir": pb_dir,
    }

    counts: Counter[str] = Counter()
    done = [0]
    t0 = time.perf_counter()

    def work(row: dict):
        try:
            state, rec = process_one(row, cfg)
        except Exception as e:  # noqa: BLE001
            state, rec = "error", {"error": repr(e), "latency_s": 0.0}
        with _lock:
            counts[state] += 1
            done[0] += 1
            if done[0] <= 20 or done[0] % 50 == 0 or done[0] == len(rows) or state not in ("ok", "cached"):
                print(
                    f"{'  ' if state in ('ok', 'cached') else '! '}[{done[0]:4d}/{len(rows)}] "
                    f"{row['subset']:23s} {row['test_id'].split('/', 1)[1][:42]:42s} "
                    f"{rec.get('latency_s', 0):6.2f}s {state}",
                    flush=True,
                )

    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        list(ex.map(work, rows))

    wall = round(time.perf_counter() - t0, 2)
    recs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(raw_dir.glob("*.json"))]
    fails = [r["test_id"] for r in recs if not r.get("ok")]
    (run_dir / "run_summary.json").write_text(
        json.dumps(
            {
                "run_id": run_dir.name,
                "finished_utc": now_utc(),
                "wall_s_this_session": wall,
                "counts_this_session": dict(counts),
                "n_files_on_disk": len(recs),
                "n_files_ok": len(recs) - len(fails),
                "failed_files": fails,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\n完成 {dict(counts)}  耗时 {wall}s -> {run_dir}")
    print(
        f"判分命令: tools/vendor/.venv-parsebench2/bin/python tools/parsebench2_score.py "
        f"{run_dir} --pipeline {pipeline} --ready-results"
    )


if __name__ == "__main__":
    main()
