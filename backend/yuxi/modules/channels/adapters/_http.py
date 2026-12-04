"""第三方频道 HTTP 与远端地址校验。"""

from urllib.parse import urlsplit

import aiohttp

IMAGE_LIMIT = 4 * 1024 * 1024
FILE_LIMIT = 5 * 1024 * 1024


def provider_url(value: str, hosts: tuple[str, ...], scheme: str = "https") -> str:
    """验证平台提供的 URL 仍在该平台的 HTTPS 或 WSS 边界内。"""
    url = urlsplit(value)
    host = url.hostname or ""
    allowed = any(host == suffix or host.endswith("." + suffix) for suffix in hosts)
    if url.scheme != scheme or not allowed or url.username or url.password or url.port not in (None, 443):
        raise ValueError("频道平台返回了无效地址")
    return value


async def request_json(http: aiohttp.ClientSession, method: str, url: str, **kwargs) -> dict:
    """请求频道平台，校验 HTTP 状态和对象响应格式。"""
    async with http.request(method, url, allow_redirects=False, **kwargs) as response:
        if not 200 <= response.status < 300:
            raise RuntimeError(f"频道平台返回 HTTP {response.status}")
        value = await response.json(content_type=None)
        if not isinstance(value, dict):
            raise ValueError("频道平台返回了无效响应")
        return value


async def download_image(http: aiohttp.ClientSession, url: str, **kwargs) -> bytes:
    """读取一张有大小上限的频道图片。"""
    data, _ = await download_media(http, url, limit=IMAGE_LIMIT, **kwargs)
    return data


# url 必须已经由平台适配器验证，limit 指定最大响应字节数。
async def download_media(http: aiohttp.ClientSession, url: str, *, limit: int, **kwargs) -> tuple[bytes, str | None]:
    """有界读取平台媒体并返回声明的文件名。"""
    async with http.get(url, allow_redirects=False, **kwargs) as response:
        if response.status != 200 or (response.content_length or 0) > limit:
            return b"", None
        data = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            if len(data) + len(chunk) > limit:
                return b"", None
            data.extend(chunk)
        disposition = response.content_disposition
        return bytes(data), disposition.filename if disposition else None
