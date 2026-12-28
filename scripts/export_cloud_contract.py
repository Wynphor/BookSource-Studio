"""Export the cloud API schema without connecting to PostgreSQL."""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "apps/cloud-api")]

from cloud_api.config import CloudConfig
from cloud_api.main import create_cloud_app


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="booksource-cloud-contract-") as scratch:
        # SQLAlchemy creates connections lazily. Skip the startup migration when only inspecting routes.
        with patch("cloud_api.main.run_cloud_migrations"):
            app = create_cloud_app(CloudConfig(
                database_url="postgresql+psycopg://", storage_dir=Path(scratch), allowed_origins=[],
            ))
        try:
            target = ROOT / "packages/api-contracts/cloud-openapi.json"
            target.write_text(json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        finally:
            app.state.engine.dispose()
    print(f"Wrote {target.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
