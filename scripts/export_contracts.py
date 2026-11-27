"""Export SourceSpec JSON Schema, Legado golden fixture, and FastAPI OpenAPI schema."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "apps" / "local-engine"))

from adapters.code_novel_reader import CodeNovelReaderAdapter
from adapters.legado3 import Legado3Adapter
from core.community import CommunityImportBundle, export_community_schemas, export_community_state_schema
from core.source_spec import export_json_schema, validate_source
from local_engine.config import EngineConfig
from local_engine.main import create_app


def main() -> None:
    # 1. SourceSpec v1 JSON Schema
    schema_path = ROOT / "core" / "schema" / "source_spec.v1.schema.json"
    schema_path.parent.mkdir(parents=True, exist_ok=True)
    schema = export_json_schema()
    schema_path.write_text(json.dumps(schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {schema_path.relative_to(ROOT)}")

    # 1b. Community SubmissionManifest v1 & CommunityIndex v1 JSON Schemas
    manifest_schema, index_schema = export_community_schemas()
    comm_schema_dir = ROOT / "community" / "schema"
    comm_schema_dir.mkdir(parents=True, exist_ok=True)
    (comm_schema_dir / "manifest.v1.schema.json").write_text(
        json.dumps(manifest_schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (comm_schema_dir / "index.v1.schema.json").write_text(
        json.dumps(index_schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    bundle_schema = CommunityImportBundle.model_json_schema()
    bundle_schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    bundle_schema["$id"] = "https://booksource-studio.local/schemas/community_import_bundle.v1.schema.json"
    (comm_schema_dir / "import_bundle.v1.schema.json").write_text(
        json.dumps(bundle_schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    state_schema = export_community_state_schema()
    (comm_schema_dir / "state.v1.schema.json").write_text(
        json.dumps(state_schema, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        "Wrote community/schema/{manifest,index,import_bundle,state}.v1.schema.json"
    )

    # 2. Legado 3 Golden Sample
    valid_spec_path = ROOT / "tests" / "fixtures" / "specs" / "valid_novel_v1.json"
    raw_spec = json.loads(valid_spec_path.read_text(encoding="utf-8"))
    validation = validate_source(raw_spec)
    assert validation.valid and validation.spec is not None, validation.diagnostics
    artifact = Legado3Adapter().export(validation.spec, "3.26101819")
    golden_path = ROOT / "tests" / "fixtures" / "golden" / "legado-3-sample.json"
    golden_path.parent.mkdir(parents=True, exist_ok=True)
    golden_path.write_text(artifact.content, encoding="utf-8")
    print(f"Wrote {golden_path.relative_to(ROOT)} (sha256={artifact.sha256[:12]})")

    # 2b. Code Novel Reader Golden Sample (same-page shared subset)
    same_page_spec_path = ROOT / "tests" / "fixtures" / "specs" / "valid_novel_same_page_v1.json"
    same_page_raw = json.loads(same_page_spec_path.read_text(encoding="utf-8"))
    same_page_val = validate_source(same_page_raw)
    assert same_page_val.valid and same_page_val.spec is not None, same_page_val.diagnostics
    cnr_artifact = CodeNovelReaderAdapter().export(same_page_val.spec, "0.7.4")
    cnr_golden_path = ROOT / "tests" / "fixtures" / "golden" / "code-novel-reader-sample.json"
    cnr_golden_path.write_text(cnr_artifact.content, encoding="utf-8")
    print(f"Wrote {cnr_golden_path.relative_to(ROOT)} (sha256={cnr_artifact.sha256[:12]})")

    # 3. FastAPI OpenAPI Contract (using isolated OS temp dir instead of fixed workspace path)
    with tempfile.TemporaryDirectory(prefix="booksource-studio-export-") as tmp_dir:
        app = create_app(EngineConfig(data_dir=Path(tmp_dir)))
        try:
            openapi_path = ROOT / "packages" / "api-contracts" / "openapi.json"
            openapi_path.parent.mkdir(parents=True, exist_ok=True)
            openapi_path.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"Wrote {openapi_path.relative_to(ROOT)}")
        finally:
            app.state.db_engine.dispose()


if __name__ == "__main__":
    main()
