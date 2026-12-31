"""Mobile asset query with delivery to the SCC-configured WeCom group."""
import hmac
import os
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

router = APIRouter()
PATH = "/scc_asset/query"
INTERNAL_PATH = "/api/v1/mde/inventory/wecom/mobile"
LEGACY_PATH = "/api/v1/mde/inventory/quick-export"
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
            or parsed.query or parsed.fragment or parsed.path not in (INTERNAL_PATH, LEGACY_PATH)):
        raise ValueError("Invalid SCC asset endpoint")
    return parsed._replace(path=INTERNAL_PATH).geturl()


@router.get(PATH)
async def query_asset(request: Request):
    params = request.query_params
    # Uvicorn builds the access log from the scope when sending the response.
    request.scope["query_string"] = b""
    if any("prefetch" in request.headers.get(k, "").lower() for k in ("purpose", "sec-purpose")):
        return message("预加载未触发推送", 200)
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
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=5),
                                     trust_env=False, follow_redirects=False) as client:
            result = await client.post(url, json={"search": search},
                                       headers={"Authorization": "Bearer " + token})
    except httpx.TimeoutException:
        return message("推送结果暂时未知，请先检查企业微信群，避免重复发送", 504)
    except (httpx.RequestError, httpx.InvalidURL, ValueError):
        return message("资产查询服务连接失败，请检查配置", 502)
    if result.status_code == 413:
        return message("匹配结果超过 100 条，请缩小查询范围，未推送", 413)
    if result.status_code in (401, 403):
        return message("SCC 内部鉴权失败", 502)
    if result.status_code == 409:
        return message("请在 SCC 资产类型正则匹配规则页面检查资产查询 Webhook 配置", 409)
    if result.status_code == 404:
        return message("未找到资产推送接口，请检查 SCC 后端版本及地址", 502)
    if result.status_code != 200:
        return message("推送未确认完成，请先检查群消息及机器人配置", 502)
    try:
        receipt = result.json()
    except ValueError:
        return message("资产查询服务响应异常", 502)
    if isinstance(receipt, dict) and type(receipt.get("total")) is int:
        count = receipt["total"]
        if count == 0 and receipt.get("sent") is False:
            return message("未查询到相关资产，未推送", 200)
        if 1 <= count <= 100 and receipt.get("sent") is True:
            return message(f"查询成功，匹配 {count} 条资产，已推送至企业微信群。", 200)
    return message("资产推送结果异常，请先检查群消息", 502)
