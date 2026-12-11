from backend_origin import backend_origin_headers, backend_web_origin
from adb_pusher import build_backend_url


def test_backend_origin_uses_configured_web_frontend(monkeypatch):
    monkeypatch.setenv("CP_ADAPT_WEB_ORIGIN", "https://desktop.example.test/entry")
    assert backend_origin_headers("https://service.example.test/list") == {
        "Origin": "https://desktop.example.test",
        "Referer": "https://desktop.example.test/",
    }
    assert build_backend_url({}, "com.example.app").startswith(
        "https://desktop.example.test/#/"
    )


def test_public_defaults_contain_no_backend_endpoint(monkeypatch):
    monkeypatch.delenv("CP_ADAPT_WEB_ORIGIN", raising=False)
    assert backend_web_origin() == ""
    assert backend_origin_headers("https://service.example.test/list") == {
        "Origin": "https://service.example.test",
        "Referer": "https://service.example.test/",
    }
    assert build_backend_url({}, "com.example.app").startswith("/#/")
    assert backend_origin_headers("http://[invalid") == {}
    assert backend_origin_headers("https://secret:password@service.example.test") == {}
