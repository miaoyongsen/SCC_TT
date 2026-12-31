"""Read-only mobile inventory download on the public listener."""
import hmac
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response

router = APIRouter()
PATH = "/scc_asset/query"
INTERNAL_PATH = "/api/v1/mde/inventory/quick-export"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
HEADERS = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
           "X-Content-Type-Options": "nosniff"}


def message(text, status):
    return PlainTextResponse(text, status_code=status, headers=HEADERS)


def upstream():
    # Reuse only the configured SCC server origin. Never accept a URL from callers.
    origin = os.getenv("SCC_WAF_URL", "http://127.0.0.1:8000/api/v1/waf/requests")
    value = os.getenv("SCC_ASSET_URL", "").strip()
    if not value:
        value = urlsplit(origin.strip())._replace(path=INTERNAL_PATH).geturl()
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path != INTERNAL_PATH):
        raise ValueError("Invalid SCC asset endpoint")
    return value


@router.get(PATH)
async def query_asset(request: Request):
    params = request.query_params
    # Uvicorn builds the access log from the scope when sending the response.
    request.scope["query_string"] = b""
    expected = os.getenv("ASSET_TOKEN", "").strip()
    if not expected:
        return message("资产查询未配置", 503)
    if len(params.getlist("key")) != 1 or not hmac.compare_digest(
        params["key"].encode(), expected.encode()
    ):
        return message("查询密钥错误", 403)
    search = params.get("search", "").strip()
    if not search or len(params.getlist("search")) != 1:
        return message("请填写一个非空的 search 参数", 422)
    token = os.getenv("SCC_API_TOKEN", "").strip()
    if not token:
        return message("未配置 SCC 内部鉴权", 503)
    try:
        url = upstream()
        async with httpx.AsyncClient(timeout=httpx.Timeout(40, connect=5),
                                     trust_env=False, follow_redirects=False) as client:
            result = await client.post(url, json={"search": search},
                                       headers={"Authorization": "Bearer " + token})
    except httpx.TimeoutException:
        return message("资产查询超时", 504)
    except (httpx.RequestError, httpx.InvalidURL, ValueError):
        return message("资产查询服务连接失败，请检查配置", 502)
    if result.status_code == 204:
        return message("未查询到相关资产", 200)
    if result.status_code == 413:
        return message("匹配结果超过 100 条，请缩小查询范围", 413)
    if result.status_code in (401,403):
        return message("SCC 内部鉴权失败", 502)
    if (result.status_code != 200 or result.headers.get("content-type","").split(";")[0] != XLSX
            or not result.content.startswith(b"PK\x03\x04")):
        return message("资产查询服务响应异常", 502)
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
    term = re.sub(r"[^\w.-]+", "_", search)[:48]
    filename = quote(f"资产查询_{term}_{stamp}.xlsx", safe="")
    disposition = f"attachment; filename=assets_{stamp}.xlsx; filename*=UTF-8''{filename}"
    return Response(result.content, media_type=XLSX,
                    headers={**HEADERS, "Content-Disposition": disposition})
