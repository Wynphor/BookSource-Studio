"""Real-site benchmark harness: crawl -> heuristic/AI generate -> local verify -> optional Docker Reader verify."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "apps" / "local-engine"))

from adapters.legado3 import Legado3Adapter
from core.runner import PageSample
from core.source_spec import validate_source
from local_engine.ai_engine import OpenAICompatibleClient, run_auto_generate_loop
from local_engine.fetcher import auto_crawl_stages
from local_engine.reader_verifier import verify_legado_source


def _safe_slug(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", name).strip("_") or "site"


async def run_one(
    site: dict,
    *,
    ai_client: OpenAICompatibleClient | None,
    reader_url: str | None,
    max_rounds: int,
    profiles_root: Path,
    export_dir: Path | None,
) -> dict:
    name = site["name"]
    base_url = site["baseUrl"]
    keyword = site.get("keyword", "")
    book_url = site.get("bookUrl")
    mode = site.get("mode", "auto")

    t0 = time.monotonic()
    crawl = await auto_crawl_stages(
        base_url=base_url,
        keyword=keyword,
        book_url=book_url,
        mode=mode,
        profiles_root=profiles_root,
    )
    samples: dict[str, list[PageSample]] = {}
    for item in crawl["captured"]:
        fp = item["page"]
        samples.setdefault(item["stage"], []).append(
            PageSample(
                pageUrl=fp.final_url,
                requestedUrl=fp.url,
                stage=item["stage"],
                html=fp.text,
                sampleFormat=fp.sample_format,
                requestMethod=fp.request_method,
                requestBodySha256=fp.request_body_sha256,
            )
        )

    if not samples:
        return {
            "name": name,
            "ok": False,
            "readerOk": None,
            "stage": "crawl",
            "captured": [],
            "elapsedSec": round(time.monotonic() - t0, 1),
            "note": "; ".join(crawl["notes"][:2]) or "no pages captured",
        }

    gen = await run_auto_generate_loop(
        ai_client=ai_client,
        stage_samples=samples,
        base_url=base_url,
        name=name,
        keyword=keyword,
        use_ai=bool(ai_client and ai_client.configured),
        max_rounds=max_rounds,
    )
    ev = gen.get("eval") or {}
    local_ok = bool(ev.get("ok"))
    chain_mode = (ev.get("chainResult") or {}).get("chainMode")
    reader_ok = None
    exported_path = None
    note = ""

    # Summarize extracted sample facts
    detail_prev = (ev.get("stageSummaries") or {}).get("detail", {}).get("preview") or {}
    toc_prev = (ev.get("stageSummaries") or {}).get("toc", {}).get("preview") or {}
    content_prev = (ev.get("stageSummaries") or {}).get("content", {}).get("preview") or {}
    extracted_summary = {
        "bookTitle": detail_prev.get("title") if isinstance(detail_prev, dict) else None,
        "chapterCount": toc_prev.get("count") if isinstance(toc_prev, dict) else None,
        "contentPreview": (content_prev.get("body") or "")[:80] if isinstance(content_prev, dict) else None,
    }

    if export_dir is not None and gen.get("spec") is not None:
        export_dir.mkdir(parents=True, exist_ok=True)
        slug = _safe_slug(name)
        (export_dir / f"{slug}.spec.json").write_text(
            json.dumps(gen["spec"], ensure_ascii=False, indent=2), encoding="utf-8"
        )

    if not local_ok:
        errs = (ev.get("schemaErrors") or []) + (ev.get("adapterErrors") or [])
        if errs:
            note = errs[0]["message"]
        else:
            cr_diags = (ev.get("chainResult") or {}).get("diagnostics") or []
            err_diags = [d for d in cr_diags if d.get("severity") == "error"]
            note = (
                f"{err_diags[0]['code']}@{err_diags[0].get('fieldPath')}: {err_diags[0]['message'][:120]}"
                if err_diags
                else "chain test failed"
            )
    else:
        val = validate_source(gen["spec"])
        if val.valid and val.spec is not None:
            toc_list = samples.get("toc") or []
            art = Legado3Adapter().export(
                val.spec,
                "3.26101819",
                check_keyword=keyword or None,
                toc_sample=toc_list[0] if toc_list else None,
                toc_continuation_samples=toc_list[1:] if len(toc_list) > 1 else None,
            )
            if export_dir is not None:
                slug = _safe_slug(name)
                out_file = export_dir / f"{slug}.legado.json"
                out_file.write_text(art.content, encoding="utf-8")
                exported_path = str(out_file)
            if reader_url:
                rv = await verify_legado_source(reader_url, art.content, keyword)
                reader_ok = bool(rv.get("ok"))
                if not reader_ok:
                    bad = next((s for s in rv.get("steps", []) if not s.get("ok")), None)
                    note = f"reader:{bad['step']} {bad.get('error')}" if bad else "reader failed"

    return {
        "name": name,
        "ok": local_ok,
        "chainMode": chain_mode,
        "readerOk": reader_ok,
        "captured": sorted(samples.keys()),
        "crawlNotes": crawl["notes"],
        "rounds": gen.get("rounds") or [],
        "extracted": extracted_summary,
        "exportedLegado": exported_path,
        "elapsedSec": round(time.monotonic() - t0, 1),
        "note": note,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark BookSource Studio V2 on real novel sites.")
    parser.add_argument("--config", default=str(REPO_ROOT / "benchmarks" / "sites.json"))
    parser.add_argument("--use-ai", action="store_true", help="Use OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL")
    parser.add_argument("--max-rounds", type=int, default=3)
    parser.add_argument("--reader-url", default="", help="Optional Docker Reader URL, e.g. http://127.0.0.1:18080")
    parser.add_argument("--export-dir", default=str(REPO_ROOT / "data" / "benchmark_exports"))
    parser.add_argument("--out", default="", help="Optional JSON report path")
    args = parser.parse_args()

    data = json.loads(Path(args.config).read_text(encoding="utf-8"))
    sites = data.get("sites", [])
    ai_client = None
    if args.use_ai:
        ai_client = OpenAICompatibleClient(
            base_url=os.environ.get("OPENAI_BASE_URL", ""),
            api_key=os.environ.get("OPENAI_API_KEY", ""),
            model=os.environ.get("OPENAI_MODEL", ""),
        )
        if not ai_client.configured:
            print("WARNING: --use-ai set but OPENAI_BASE_URL/OPENAI_MODEL missing; falling back to heuristics.")
            ai_client = None
        else:
            print(f"Using AI model: {ai_client.model} @ {ai_client.base_url}")

    profiles_root = REPO_ROOT / "data" / "profiles"
    profiles_root.mkdir(parents=True, exist_ok=True)
    export_dir = Path(args.export_dir) if args.export_dir else None

    results = []
    for s in sites:
        res = await run_one(
            s,
            ai_client=ai_client,
            reader_url=args.reader_url or None,
            max_rounds=args.max_rounds,
            profiles_root=profiles_root,
            export_dir=export_dir,
        )
        status = "PASS" if res["ok"] else "FAIL"
        r_str = "" if res["readerOk"] is None else f" | Reader={'PASS' if res['readerOk'] else 'FAIL'}"
        mode_str = f" [{res['chainMode']}]" if res.get("chainMode") else ""
        n_rounds = len(res.get("rounds") or [])
        ext = res.get("extracted") or {}
        ext_str = ""
        if ext.get("bookTitle") or ext.get("chapterCount"):
            ext_str = f" | 《{ext.get('bookTitle') or '?'}》 {ext.get('chapterCount') or '?'}章"
        print(f"[{status}] {res['name']}{mode_str} ({res['elapsedSec']}s, rounds={n_rounds}, stages={res['captured']}){ext_str}{r_str} {res['note']}")
        results.append(res)

    passed = sum(1 for r in results if r["ok"])
    print(f"\nLocal pass rate: {passed}/{len(results)} ({(passed / len(results) * 100) if results else 0:.0f}%)")
    if args.out:
        Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(main())
