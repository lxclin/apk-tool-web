"""Configuration for a deployment's adaptation backend web origin."""

import os
from urllib.parse import urlsplit


def backend_web_origin(api_url: str = "") -> str:
    value = os.getenv("CP_ADAPT_WEB_ORIGIN", "").strip() or api_url
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def backend_origin_headers(api_url: str) -> dict[str, str]:
    origin = backend_web_origin(api_url)
    return {"Origin": origin, "Referer": f"{origin}/"} if origin else {}
