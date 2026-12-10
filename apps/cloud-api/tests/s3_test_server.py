"""Controlled loopback S3-compatible FastAPI test server with strict AWS SigV4 verification and fault injection."""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Request, Response

_AUTH_RE = re.compile(
    r"^AWS4-HMAC-SHA256\s+"
    r"Credential=(?P<access_key>[^/]+)/(?P<date>\d{8})/(?P<region>[^/]+)/s3/aws4_request,\s*"
    r"SignedHeaders=(?P<signed_headers>[^,]+),\s*"
    r"Signature=(?P<signature>[0-9a-fA-F]{64})$"
)


@dataclass
class MockS3State:
    bucket: str
    access_key_id: str
    secret_access_key: str
    region: str = "us-east-1"
    session_token: str | None = None
    objects: dict[str, bytes] = field(default_factory=dict)
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    fail_put: bool = False
    fail_get: bool = False
    fail_delete: bool = False
    fail_head: bool = False

    def has_object(self, physical_key: str) -> bool:
        return physical_key in self.objects

    def list_keys(self) -> list[str]:
        return sorted(self.objects.keys())

    def tamper_object(self, physical_key: str, new_data: bytes) -> None:
        self.objects[physical_key] = new_data

    def delete_object_direct(self, physical_key: str) -> None:
        self.objects.pop(physical_key, None)


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _verify_sigv4(state: MockS3State, request: Request, body: bytes) -> tuple[bool, str]:
    auth = request.headers.get("authorization")
    if not auth:
        return False, "Missing Authorization header."
    match = _AUTH_RE.fullmatch(auth.strip())
    if not match:
        return False, "Malformed AWS SigV4 Authorization header."
    if match.group("access_key") != state.access_key_id:
        return False, "Invalid AccessKeyId."
    if match.group("region") != state.region:
        return False, "Region mismatch."
    if state.session_token and request.headers.get("x-amz-security-token") != state.session_token:
        return False, "Invalid security token."

    amz_date = request.headers.get("x-amz-date", "")
    date_stamp = match.group("date")
    if not amz_date.startswith(date_stamp):
        return False, "Date header mismatch."

    expected_payload_sha = hashlib.sha256(body).hexdigest()
    hdr_payload_sha = request.headers.get("x-amz-content-sha256", "")
    if hdr_payload_sha.lower() != expected_payload_sha:
        return False, "Payload SHA-256 header mismatch."

    signed_headers = [h.strip().lower() for h in match.group("signed_headers").split(";") if h.strip()]
    canonical_headers = "".join(f"{h}:{(request.headers.get(h) or '').strip()}\n" for h in signed_headers)

    raw_path = request.url.path or "/"
    canonical_uri = quote(raw_path, safe="/-_.~")
    if request.query_params:
        pairs = sorted(
            (quote(k, safe="-_.~"), quote(v, safe="-_.~"))
            for k, v in request.query_params.multi_items()
        )
        canonical_query = "&".join(f"{k}={v}" for k, v in pairs)
    else:
        canonical_query = ""

    canonical_request = "\n".join(
        [
            request.method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            ";".join(signed_headers),
            expected_payload_sha,
        ]
    )
    credential_scope = f"{date_stamp}/{state.region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    k_date = _hmac_sha256(("AWS4" + state.secret_access_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, state.region)
    k_service = _hmac_sha256(k_region, "s3")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    expected_sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_sig, match.group("signature").lower()):
        return False, "SignatureDoesNotMatch."
    return True, "ok"


def _extract_bucket_and_key(state: MockS3State, request: Request, path_rest: str) -> tuple[str | None, str]:
    host_hdr = (request.headers.get("host") or "").split(":", 1)[0].lower()
    if host_hdr.startswith(f"{state.bucket}."):
        return state.bucket, path_rest.lstrip("/")
    trimmed = path_rest.lstrip("/")
    if "/" not in trimmed:
        return trimmed or None, ""
    bucket, key = trimmed.split("/", 1)
    return bucket, key


def create_mock_s3_app(state: MockS3State) -> FastAPI:
    """Create a loopback S3-compatible server enforcing SigV4 authentication and no anonymous access."""
    app = FastAPI(title="Mock S3 Private Storage Server", docs_url=None, redoc_url=None)

    @app.api_route("/{full_path:path}", methods=["GET", "PUT", "HEAD", "DELETE"])
    async def handle_s3(full_path: str, request: Request) -> Response:
        body = await request.body()
        method = request.method.upper()
        bucket, physical_key = _extract_bucket_and_key(state, request, full_path)

        ok, auth_msg = _verify_sigv4(state, request, body)
        state.audit_log.append(
            {
                "method": method,
                "bucket": bucket,
                "physicalKey": physical_key,
                "authenticated": ok,
                "byteSize": len(body),
            }
        )
        if not ok:
            return Response(content=auth_msg, status_code=403, media_type="text/plain")
        if bucket != state.bucket or not physical_key:
            return Response(content="NoSuchBucket", status_code=404, media_type="text/plain")

        if method == "PUT":
            if state.fail_put:
                return Response(content="Simulated PUT failure", status_code=503, media_type="text/plain")
            state.objects[physical_key] = body
            etag = hashlib.md5(body).hexdigest()
            return Response(content=b"", status_code=200, headers={"ETag": f'"{etag}"'})

        if method == "GET":
            if state.fail_get:
                return Response(content="Simulated GET failure", status_code=503, media_type="text/plain")
            if physical_key not in state.objects:
                return Response(content="NoSuchKey", status_code=404, media_type="text/plain")
            raw = state.objects[physical_key]
            return Response(
                content=raw,
                status_code=200,
                media_type="application/octet-stream",
                headers={"Content-Length": str(len(raw))},
            )

        if method == "HEAD":
            if state.fail_head:
                return Response(content=b"", status_code=503)
            if physical_key not in state.objects:
                return Response(content=b"", status_code=404)
            raw = state.objects[physical_key]
            return Response(content=b"", status_code=200, headers={"Content-Length": str(len(raw))})

        if method == "DELETE":
            if state.fail_delete:
                return Response(content="Simulated DELETE failure", status_code=503, media_type="text/plain")
            state.objects.pop(physical_key, None)
            return Response(content=b"", status_code=204)

        return Response(content="MethodNotAllowed", status_code=405, media_type="text/plain")

    return app
