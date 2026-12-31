"""WAF block proxy: public 8081 -> authenticated SCC 8000 WAF API.

Only forwards validated block_ip. Secrets never appear in responses or logs.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import QueryParams

from . import asset_proxy

logger = logging.getLogger("scc_tt.waf")
router = APIRouter()

DEFAULT_SCC_WAF_URL = "http://127.0.0.1:8000/api/v1/waf/requests"


PATH = "/waf_ip/update"


def verify_token(supplied: str) -> None:
    expected = os.getenv("WAF_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="WAF proxy is not configured")
    if not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="invalid WAF token")


def validate_block_ip(value: str) -> str:
    """Reject empty or invalid entries before any SCC network request."""
    if not value or not value.strip():
        raise HTTPException(status_code=422, detail="block_ip cannot be empty")

    # A trailing comma or two consecutive commas indicates a missing IP.
    groups = re.split(r"[,，;；]", value)
    if any(not group.strip() for group in groups):
        raise HTTPException(status_code=422, detail="block_ip contains an empty IP/CIDR entry")

    items = []
    for group in groups:
        items.extend(group.split())
    if not items:
        raise HTTPException(status_code=422, detail="block_ip cannot be empty")
    for item in items:
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"invalid IP/CIDR: {item}")
    return ",".join(dict.fromkeys(items))


def upstream_config() -> tuple[str, str]:
    token = os.getenv("SCC_API_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="SCC_API_TOKEN is not configured")
    url = os.getenv("SCC_WAF_URL", DEFAULT_SCC_WAF_URL).strip()
    parsed = urlsplit(url)
    # Never send the privileged SCC API token to a URL with credentials,
    # fragments, query strings, or an unexpected API path.
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path != "/api/v1/waf/requests"):
        raise HTTPException(status_code=503, detail="SCC_WAF_URL configuration is invalid")
    return url, token


async def forward(block_ip: str) -> JSONResponse:
    url, token = upstream_config()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(40.0, connect=5.0),
                                     follow_redirects=False,
                                     trust_env=False) as client:
            response = await client.post(
                url,
                json={"block_ip": block_ip},
                headers={"Authorization": "Bearer " + token},
            )
    except httpx.TimeoutException:
        # SCC may already have written to S3 even if this connection timed out.
        logger.warning("WAF upstream timeout; outcome may be unknown")
        raise HTTPException(
            status_code=504,
            detail="SCC response timeout; submission status unknown, do not retry blindly",
        )
    except httpx.RequestError as exc:
        logger.warning("WAF upstream network error: %s", type(exc).__name__)
        raise HTTPException(status_code=502, detail="SCC connection failed")

    if 300 <= response.status_code < 400:
        raise HTTPException(status_code=502, detail="unexpected SCC redirect")
    try:
        payload = response.json()
    except ValueError:
        logger.error("WAF upstream returned non-JSON response, status=%s", response.status_code)
        raise HTTPException(status_code=502, detail="SCC returned a non-JSON response")
    # Return SCC's original JSON and HTTP status; never forward upstream headers.
    return JSONResponse(status_code=response.status_code, content=payload, headers={"Cache-Control": "no-store"})


def unique_fields(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate field")
    return dict(pairs)


@router.get(PATH)
@router.post(PATH)
async def query(request: Request):
    params = request.query_params
    request.scope["query_string"] = b""
    if any("prefetch" in request.headers.get(k, "").lower() for k in ("purpose", "sec-purpose")):
        return asset_proxy.message("预加载未执行操作", 200)
    if request.method == "POST":
        if params and set(params) != {"route"}:
            raise HTTPException(422, "POST 仅允许在 URL 中指定 route")
        try:
            data = json.loads(await request.body(), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            raise HTTPException(422, "JSON 格式错误或参数重复")
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise HTTPException(422, "请使用字符串参数")
        if params:
            if len(params.getlist("route")) != 1 or "route" in data:
                raise HTTPException(422, "route 不能重复")
            data["route"] = params["route"]
        try:
            params = QueryParams(data)
        except UnicodeError:
            raise HTTPException(422, "参数编码错误")
    if len(params.multi_items()) != len(params.keys()):
        raise HTTPException(422, "参数不能重复")
    route = params.get("route")
    if route == "asset":
        if set(params) != {"route", "key", "search"}:
            raise HTTPException(422, "资产查询需要 key 和 search")
        return await asset_proxy.deliver_asset(params)
    if route == "waf":
        if set(params) != {"route", "token", "block_ip"}:
            raise HTTPException(422, "WAF 封禁需要 token 和 block_ip")
        if not params["token"] or not 1 <= len(params["block_ip"]) <= 20000:
            raise HTTPException(422, "请检查 token 和 block_ip 的长度")
        verify_token(params["token"])
        return await forward(validate_block_ip(params["block_ip"]))
    raise HTTPException(422, "route 必须为 asset 或 waf")
