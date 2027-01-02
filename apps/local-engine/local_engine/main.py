"""BookSource Studio V2 — lean FastAPI local server + static SPA host."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from adapters.legado3 import Legado3Adapter
from core import runner
from core.legado_import import import_legado_book_source
from core.source_spec import validate_source

from .ai_engine import OpenAICompatibleClient, evaluate_spec, run_ai_repair, run_auto_generate_loop
from .config import EngineConfig, ensure_data_dirs
from .cross_check import run_live_cross_check
from .db import StudioDB
from .fetcher import auto_crawl_stages, fetch_page, open_interactive_browser
from .legado_phone import build_share_payload, push_to_legado_web, test_legado_web
from .preflight import preflight_sites_batch
from .reader_verifier import check_reader_health, verify_legado_source

StageName = Literal["search", "detail", "toc", "content", "explore"]


class SettingsUpdateBody(BaseModel):
    ai: dict[str, Any] | None = None
    reader: dict[str, Any] | None = None
    legado: dict[str, Any] | None = None


class ProjectCreateBody(BaseModel):
    name: str = ""
    baseUrl: str
    lastKeyword: str = ""
    spec: dict[str, Any] | None = None


class ProjectUpdateBody(BaseModel):
    name: str | None = None
    baseUrl: str | None = None
    lastKeyword: str | None = None
    spec: dict[str, Any] | None = None
    clearSpec: bool = False


class LegadoImportBody(BaseModel):
    rawJson: str
    index: int = 0
    projectName: str | None = None
    createProject: bool = True


class FetchBody(BaseModel):
    stage: StageName
    pageUrl: str
    pageIndex: int = 0
    mode: Literal["auto", "http", "browser"] = "auto"
    method: Literal["GET", "POST"] = "GET"
    formData: dict[str, str] | None = None
    charset: Literal["auto", "utf-8", "gbk"] = "auto"
    html: str | None = None
    sampleFormat: Literal["html", "json"] | None = None


class AutoCrawlBody(BaseModel):
    baseUrl: str | None = None
    keyword: str = ""
    bookUrl: str | None = None
    mode: Literal["auto", "http", "browser"] = "auto"
    followPagination: bool = True


class OpenBrowserBody(BaseModel):
    url: str | None = None


class TestBody(BaseModel):
    keyword: str = ""
    spec: dict[str, Any] | None = None


class CrossCheckBody(BaseModel):
    spec: dict[str, Any] | None = None
    timeoutSeconds: float = Field(default=12.0, ge=3.0, le=25.0)


class GenerateBody(BaseModel):
    keyword: str = ""
    instruction: str = ""
    useAi: bool = True
    maxRounds: int = Field(default=3, ge=1, le=5)
    skipAiIfHeuristicOk: bool = True


class RepairBody(BaseModel):
    keyword: str = ""
    instruction: str = ""
    maxRounds: int = Field(default=2, ge=1, le=4)


class VerifyReaderBody(BaseModel):
    keyword: str = ""
    readerUrl: str | None = None
    keepInReader: bool = False
    chapterIndex: int = 0


class PushLegadoBody(BaseModel):
    webUrl: str | None = None
    token: str | None = None


class PreflightBatchBody(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=20)
    deepSample: bool = True
    timeoutSeconds: float = Field(default=10.0, ge=3.0, le=20.0)


def _build_ai_client(db: StudioDB) -> OpenAICompatibleClient:
    ai_cfg = db.get_settings()["ai"]
    return OpenAICompatibleClient(
        base_url=str(ai_cfg.get("baseUrl") or ""),
        api_key=str(ai_cfg.get("apiKey") or ""),
        model=str(ai_cfg.get("model") or ""),
        timeout=float(ai_cfg.get("timeoutSeconds") or 60),
    )


def create_app(config: EngineConfig | None = None) -> FastAPI:
    cfg = config or EngineConfig()
    dirs = ensure_data_dirs(cfg.data_dir)
    db = StudioDB(dirs["db"] / "studio_v2.db", dirs["snapshots"])
    profiles_root = dirs["profiles"]

    app = FastAPI(title="BookSource Studio V2", version="0.2.0")
    app.state.config = cfg
    app.state.db = db
    app.state.profiles_root = profiles_root

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        s = db.get_settings()
        ai = s["ai"]
        legado = s["legado"]
        return {
            "ok": True,
            "version": "0.2.0",
            "aiConfigured": bool(ai.get("baseUrl") and ai.get("model")),
            "legadoConfigured": bool(legado.get("webUrl")),
            "lanListening": cfg.host in ("0.0.0.0", "::"),
            "readerUrl": s["reader"].get("baseUrl"),
        }

    # ── Settings ─────────────────────────────────────────────────────────────

    @app.get("/api/settings")
    async def get_settings() -> dict[str, Any]:
        return db.get_public_settings()

    @app.put("/api/settings")
    async def put_settings(body: SettingsUpdateBody) -> dict[str, Any]:
        return db.update_settings(ai=body.ai, reader=body.reader, legado=body.legado)

    @app.post("/api/settings/test-ai")
    async def test_ai_settings(body: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg_ai = dict(db.get_settings()["ai"])
        if isinstance(body, dict):
            if body.get("baseUrl"):
                cfg_ai["baseUrl"] = str(body["baseUrl"])
            if body.get("apiKey") and body["apiKey"] != "__KEEP__":
                cfg_ai["apiKey"] = str(body["apiKey"])
            if body.get("model"):
                cfg_ai["model"] = str(body["model"])
        client = OpenAICompatibleClient(
            base_url=str(cfg_ai.get("baseUrl") or ""),
            api_key=str(cfg_ai.get("apiKey") or ""),
            model=str(cfg_ai.get("model") or "probe"),
            timeout=15.0,
        )
        return await client.test_connection()

    @app.post("/api/settings/test-reader")
    async def test_reader_settings(body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = str((body or {}).get("baseUrl") or db.get_settings()["reader"].get("baseUrl") or "")
        return await check_reader_health(url)

    @app.post("/api/settings/test-legado")
    async def test_legado_settings(body: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg_leg = dict(db.get_settings()["legado"])
        if isinstance(body, dict):
            if body.get("webUrl") is not None:
                cfg_leg["webUrl"] = str(body["webUrl"])
            if body.get("token") is not None and body["token"] != "__KEEP__":
                cfg_leg["token"] = str(body["token"])
        return await test_legado_web(
            str(cfg_leg.get("webUrl") or ""),
            token=str(cfg_leg.get("token") or ""),
        )

    @app.post("/api/preflight")
    async def preflight_batch(body: PreflightBatchBody) -> dict[str, Any]:
        return await preflight_sites_batch(
            body.urls,
            timeout=body.timeoutSeconds,
            deep_sample=body.deepSample,
            verify_ssl=cfg.verify_ssl,
            profiles_root=profiles_root,
        )

    # ── Projects ─────────────────────────────────────────────────────────────

    @app.get("/api/projects")
    async def list_projects() -> list[dict[str, Any]]:
        return db.list_projects()

    @app.post("/api/projects", status_code=201)
    async def create_project(body: ProjectCreateBody) -> dict[str, Any]:
        base = body.baseUrl.strip()
        if not base.startswith(("http://", "https://")):
            raise HTTPException(status_code=422, detail="baseUrl must start with http:// or https://")
        return db.create_project(
            name=body.name.strip() or base,
            base_url=base,
            spec=body.spec,
            last_keyword=body.lastKeyword,
        )

    @app.get("/api/projects/{project_id}")
    async def get_project(project_id: str) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return proj

    @app.put("/api/projects/{project_id}")
    async def update_project(project_id: str, body: ProjectUpdateBody) -> dict[str, Any]:
        proj = db.update_project(
            project_id,
            name=body.name,
            base_url=body.baseUrl,
            spec=body.spec,
            clear_spec=body.clearSpec,
            last_keyword=body.lastKeyword,
        )
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        return proj

    @app.delete("/api/projects/{project_id}")
    async def delete_project(project_id: str) -> dict[str, Any]:
        if not db.delete_project(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True}

    @app.post("/api/projects/import-legado")
    async def import_legado(body: LegadoImportBody) -> dict[str, Any]:
        try:
            parsed = json.loads(body.rawJson)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid JSON: {exc}") from exc
        if isinstance(parsed, list):
            if not (0 <= body.index < len(parsed)):
                raise HTTPException(status_code=422, detail=f"Index {body.index} out of range ({len(parsed)} items)")
            target = parsed[body.index]
        else:
            target = parsed
        res = import_legado_book_source(target)
        project = None
        if body.createProject and res.baseUrl:
            kw = ""
            if isinstance(res.candidateSpec, dict):
                kw = str((res.candidateSpec.get("search") or {}).get("checkKeyword") or "")
            project = db.create_project(
                name=body.projectName or res.sourceName or res.baseUrl,
                base_url=res.baseUrl,
                spec=res.candidateSpec,
                last_keyword=kw,
            )
        return {
            "importResult": res.model_dump(mode="json"),
            "project": project,
        }

    # ── Fetching & Browser ───────────────────────────────────────────────────

    @app.post("/api/projects/{project_id}/fetch")
    async def fetch_stage_snapshot(project_id: str, body: FetchBody) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")

        if body.html is not None:
            raw = body.html
            sfmt: Literal["html", "json"] = body.sampleFormat or (
                "json" if raw.lstrip().startswith(("{", "[")) else "html"
            )
            snap = db.save_snapshot(
                project_id,
                stage=body.stage,
                page_url=body.pageUrl,
                html=raw,
                page_index=body.pageIndex,
                final_url=body.pageUrl,
                request_method=body.method,
                charset="utf-8" if body.charset == "auto" else body.charset,
                fetch_mode="manual",
                sample_format=sfmt,
            )
            return {"snapshot": snap, "notes": [], "project": db.get_project(project_id)}

        try:
            fp = await fetch_page(
                body.pageUrl,
                mode=body.mode,
                method=body.method,
                form_data=body.formData,
                charset=body.charset,
                timeout=cfg.default_timeout,
                verify_ssl=cfg.verify_ssl,
                referer=proj["baseUrl"],
                profiles_root=profiles_root,
                browser_channel=cfg.browser_channel,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        snap = db.save_snapshot(
            project_id,
            stage=body.stage,
            page_url=fp.url,
            html=fp.text,
            page_index=body.pageIndex,
            final_url=fp.final_url,
            request_method=fp.request_method,
            request_body_sha256=fp.request_body_sha256,
            charset=fp.charset,
            fetch_mode=fp.fetch_mode,
            sample_format=fp.sample_format,
        )
        return {"snapshot": snap, "notes": fp.notes, "statusCode": fp.status_code, "project": db.get_project(project_id)}

    @app.post("/api/projects/{project_id}/auto-crawl")
    async def auto_crawl(project_id: str, body: AutoCrawlBody) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        base_url = (body.baseUrl or proj["baseUrl"]).strip().rstrip("/")
        kw = body.keyword.strip() or proj["lastKeyword"]
        if kw != proj["lastKeyword"]:
            db.update_project(project_id, last_keyword=kw, base_url=base_url)

        result = await auto_crawl_stages(
            base_url=base_url,
            keyword=kw,
            book_url=body.bookUrl,
            spec_dict=proj["spec"],
            mode=body.mode,
            timeout=cfg.default_timeout,
            verify_ssl=cfg.verify_ssl,
            profiles_root=profiles_root,
            browser_channel=cfg.browser_channel,
            follow_pagination=body.followPagination,
        )
        saved: list[dict[str, Any]] = []
        for item in result["captured"]:
            fp = item["page"]
            snap = db.save_snapshot(
                project_id,
                stage=item["stage"],
                page_url=fp.url,
                html=fp.text,
                page_index=int(item["pageIndex"]),
                final_url=fp.final_url,
                request_method=fp.request_method,
                request_body_sha256=fp.request_body_sha256,
                request_meta=fp.request_meta,
                charset=fp.charset,
                fetch_mode=fp.fetch_mode,
                sample_format=fp.sample_format,
            )
            saved.append(snap)
        return {"saved": saved, "notes": result["notes"], "project": db.get_project(project_id)}

    @app.post("/api/projects/{project_id}/browser/open")
    async def browser_open(project_id: str, body: OpenBrowserBody | None = None) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        target_url = (body.url if body and body.url else proj["baseUrl"]).strip()
        try:
            return await open_interactive_browser(
                target_url,
                profiles_root=profiles_root,
                browser_channel=cfg.browser_channel,
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # ── Test, Generate, Repair ───────────────────────────────────────────────

    @app.post("/api/projects/{project_id}/test")
    async def test_project(project_id: str, body: TestBody) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        spec_dict = body.spec if body.spec is not None else proj["spec"]
        if not isinstance(spec_dict, dict):
            raise HTTPException(status_code=422, detail="Project has no SourceSpec yet")
        kw = body.keyword.strip() or proj["lastKeyword"]
        samples = db.load_stage_samples(project_id)
        ev = evaluate_spec(spec_dict, samples, kw)
        db.update_project(project_id, spec=spec_dict if body.spec is not None else None, last_keyword=kw, last_test=ev)
        return ev

    @app.post("/api/projects/{project_id}/cross-check")
    async def cross_check_project(project_id: str, body: CrossCheckBody | None = None) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        spec_dict = (body.spec if body and body.spec is not None else proj["spec"])
        if not isinstance(spec_dict, dict):
            raise HTTPException(status_code=422, detail="Project has no SourceSpec yet")
        samples = db.load_stage_samples(project_id)
        timeout_sec = float(body.timeoutSeconds) if body else 12.0
        return await run_live_cross_check(
            spec_dict,
            samples,
            profiles_root=profiles_root,
            timeout=timeout_sec,
            verify_ssl=cfg.verify_ssl,
            browser_channel=cfg.browser_channel,
        )

    @app.post("/api/projects/{project_id}/generate")
    async def generate_project_spec(project_id: str, body: GenerateBody) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        samples = db.load_stage_samples(project_id)
        if not samples:
            raise HTTPException(status_code=422, detail="请先采集或粘贴至少一个页面样本")
        kw = body.keyword.strip() or proj["lastKeyword"]
        ai_client = _build_ai_client(db) if body.useAi else None
        search_request_meta = db.load_search_request_meta(project_id)
        out = await run_auto_generate_loop(
            ai_client=ai_client,
            stage_samples=samples,
            base_url=proj["baseUrl"],
            name=proj["name"],
            keyword=kw,
            existing_spec=proj["spec"],
            instruction=body.instruction,
            use_ai=body.useAi,
            max_rounds=body.maxRounds,
            skip_ai_if_heuristic_ok=(body.skipAiIfHeuristicOk and not body.instruction.strip()),
            search_request_meta=search_request_meta,
        )
        if out.get("spec") is not None:
            db.update_project(
                project_id,
                spec=out["spec"],
                last_keyword=kw,
                last_test=out.get("eval"),
            )
        out["project"] = db.get_project(project_id)
        return out

    @app.post("/api/projects/{project_id}/repair")
    async def repair_project_spec(project_id: str, body: RepairBody) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if not isinstance(proj["spec"], dict):
            raise HTTPException(status_code=422, detail="请先生成或导入书源规则")
        ai_client = _build_ai_client(db)
        if not ai_client.configured:
            raise HTTPException(status_code=400, detail="请先在设置中配置 OpenAI 兼容 API（Base URL / Model）")
        samples = db.load_stage_samples(project_id)
        kw = body.keyword.strip() or proj["lastKeyword"]
        try:
            out = await run_ai_repair(
                ai_client=ai_client,
                current_spec=proj["spec"],
                stage_samples=samples,
                base_url=proj["baseUrl"],
                name=proj["name"],
                keyword=kw,
                instruction=body.instruction,
                max_rounds=body.maxRounds,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if out.get("spec") is not None:
            db.update_project(
                project_id,
                spec=out["spec"],
                last_keyword=kw,
                last_test=out.get("eval"),
            )
        out["project"] = db.get_project(project_id)
        return out

    # ── Export & Live Docker Reader Verify ───────────────────────────────────

    def _export_legado_artifact(project_id: str) -> tuple[Any, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if not isinstance(proj["spec"], dict):
            raise HTTPException(status_code=422, detail="Project has no SourceSpec yet")
        val = validate_source(proj["spec"])
        if not val.valid or val.spec is None:
            return None, JSONResponse(
                status_code=422,
                content={"ok": False, "diagnostics": [d.model_dump(mode="json") for d in val.diagnostics]},
            )
        samples = db.load_stage_samples(project_id)
        toc_list = samples.get("toc") or []
        adapter = Legado3Adapter()
        chk = adapter.check(
            val.spec,
            "3.26101819",
            toc_sample=toc_list[0] if toc_list else None,
            toc_continuation_samples=toc_list[1:] if len(toc_list) > 1 else None,
        )
        if not chk.ok:
            return None, JSONResponse(
                status_code=422,
                content={"ok": False, "diagnostics": [d.model_dump(mode="json") for d in chk.diagnostics]},
            )
        art = adapter.export(
            val.spec,
            "3.26101819",
            check_keyword=proj["lastKeyword"] or None,
            toc_sample=toc_list[0] if toc_list else None,
            toc_continuation_samples=toc_list[1:] if len(toc_list) > 1 else None,
        )
        return art, None

    @app.get("/api/projects/{project_id}/export/legado")
    async def export_legado(project_id: str) -> Any:
        art, err_resp = _export_legado_artifact(project_id)
        if err_resp is not None:
            return err_resp
        return {
            "ok": True,
            "filename": art.filename,
            "content": art.content,
            "sha256": art.sha256,
            "warnings": [w.model_dump(mode="json") for w in art.warnings],
        }

    @app.get("/api/projects/{project_id}/legado.json")
    async def export_legado_raw(project_id: str) -> Response:
        art, err_resp = _export_legado_artifact(project_id)
        if err_resp is not None:
            return err_resp
        return Response(
            content=art.content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": "inline", "Cache-Control": "no-store"},
        )

    @app.get("/api/projects/{project_id}/share/legado")
    async def share_legado(project_id: str, lanIp: str | None = None) -> Any:
        art, err_resp = _export_legado_artifact(project_id)
        if err_resp is not None:
            return err_resp
        return build_share_payload(
            art.content,
            project_id=project_id,
            port=cfg.port,
            host_bound=cfg.host,
            override_lan_ip=lanIp,
        )

    @app.post("/api/projects/{project_id}/push-legado")
    async def push_legado(project_id: str, body: PushLegadoBody | None = None) -> Any:
        art, err_resp = _export_legado_artifact(project_id)
        if err_resp is not None:
            return err_resp
        cfg_leg = db.get_settings()["legado"]
        web_url = str((body.webUrl if body and body.webUrl else cfg_leg.get("webUrl")) or "")
        tok = str(
            (body.token if body and body.token is not None and body.token != "__KEEP__" else cfg_leg.get("token"))
            or ""
        )
        return await push_to_legado_web(
            web_url,
            art.content,
            token=tok,
            timeout=float(cfg_leg.get("timeoutSeconds") or 10),
        )

    @app.post("/api/projects/{project_id}/verify-reader")
    async def verify_reader(project_id: str, body: VerifyReaderBody) -> dict[str, Any]:
        proj = db.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if not isinstance(proj["spec"], dict):
            raise HTTPException(status_code=422, detail="Project has no SourceSpec yet")
        val = validate_source(proj["spec"])
        if not val.valid or val.spec is None:
            raise HTTPException(status_code=422, detail="SourceSpec validation failed")
        samples = db.load_stage_samples(project_id)
        toc_list = samples.get("toc") or []
        adapter = Legado3Adapter()
        kw = body.keyword.strip() or proj["lastKeyword"] or val.spec.search.checkKeyword or "星"
        art = adapter.export(
            val.spec,
            "3.26101819",
            check_keyword=kw,
            toc_sample=toc_list[0] if toc_list else None,
            toc_continuation_samples=toc_list[1:] if len(toc_list) > 1 else None,
        )
        reader_url = (body.readerUrl or db.get_settings()["reader"].get("baseUrl") or "http://127.0.0.1:18080").strip()
        res = await verify_legado_source(
            reader_url,
            art.content,
            kw,
            timeout=float(db.get_settings()["reader"].get("timeoutSeconds") or 20),
            keep_in_reader=body.keepInReader,
            chapter_index=body.chapterIndex,
        )
        db.update_project(project_id, reader_test=res)
        return res

    # ── Static SPA Mount ─────────────────────────────────────────────────────

    if cfg.web_dist_dir is not None and cfg.web_dist_dir.is_dir():
        dist_root = cfg.web_dist_dir.resolve()
        index_html = dist_root / "index.html"

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="API route not found")
            if full_path:
                candidate = (dist_root / full_path).resolve()
                if candidate.is_file() and dist_root in candidate.parents:
                    return FileResponse(candidate)
            if index_html.is_file():
                return FileResponse(index_html)
            raise HTTPException(status_code=404, detail="Frontend build not found")

    return app
