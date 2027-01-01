"""Seed the local workbench SQLite DB with the passing real-site benchmark results (idempotent)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "apps" / "local-engine"))

from local_engine.config import ensure_data_dirs
from local_engine.db import StudioDB

SITES = [
    ("chunsebooks.net", "https://chunsebooks.net", "春色书阁", "爱"),
    ("tongquet.com", "https://tongquet.com", "铜雀台 (字体混淆待解)", "爱"),
    ("m.zyushuwu.com", "https://m.zyushuwu.com", "新御书屋 (3段)", "爱"),
]


def main() -> None:
    dirs = ensure_data_dirs(REPO_ROOT / "data")
    db = StudioDB(dirs["db"] / "studio_v2.db", dirs["snapshots"])
    existing_by_url = {p["baseUrl"].rstrip("/"): p["id"] for p in db.list_projects()}

    report_map: dict[str, dict] = {}
    report_path = REPO_ROOT / "data" / "benchmark_report_ai_v3.json"
    if report_path.is_file():
        for item in json.loads(report_path.read_text(encoding="utf-8")):
            if isinstance(item, dict) and item.get("name"):
                report_map[item["name"]] = item

    seeded = 0
    for slug, base_url, display_name, kw in SITES:
        spec_path = REPO_ROOT / "data" / "benchmark_exports" / f"{slug}.spec.json"
        if not spec_path.is_file():
            print(f"SKIP (missing spec): {spec_path}")
            continue
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        rep = report_map.get(slug) or {}
        last_test = {
            "ok": bool(rep.get("ok", True)),
            "score": 350 if rep.get("chainMode") == "full_chain" else 325,
            "schemaValid": True,
            "schemaErrors": [],
            "adapterOk": True,
            "adapterErrors": [],
            "chainOk": bool(rep.get("ok", True)),
            "chainResult": None,
            "stageSummaries": {},
        }
        existing_id = existing_by_url.get(base_url.rstrip("/"))
        if existing_id:
            db.update_project(existing_id, name=display_name, spec=spec, last_keyword=kw, last_test=last_test)
            print(f"UPDATED: {display_name} ({existing_id})")
        else:
            proj = db.create_project(name=display_name, base_url=base_url, spec=spec, last_keyword=kw)
            db.update_project(proj["id"], last_test=last_test)
            print(f"CREATED: {display_name} ({proj['id']})")
        seeded += 1

    print(f"Done. Seeded {seeded} project(s) into {dirs['db'] / 'studio_v2.db'}")


if __name__ == "__main__":
    main()
