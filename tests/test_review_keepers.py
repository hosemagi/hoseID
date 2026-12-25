"""Review-page Keepers proxy routes (app.py): call handlers directly with a
fake config and a fake hoseid.hoseserv.request — never the real credentials."""
import pytest
from fastapi import HTTPException

import app


class Resp:
    def __init__(self, data): self._d = data
    def json(self): return self._d


@pytest.fixture
def fake(monkeypatch):
    calls = []
    monkeypatch.setattr(app, "all_images",
                        lambda: {"sha256:" + "a" * 64: {
                            "station": "Deck", "captured_at": "2026-09-01T07:00"}})
    monkeypatch.setattr(app, "_keepers_call",
                        lambda method, path, body=None: calls.append((method, path, body)) or
                        {"ids": [], "assets": ["sha256:" + "a" * 64]})
    return calls


def test_star_and_unstar_and_list(fake):
    assert app.star_capture("sha256:" + "a" * 64) == {"ok": True, "starred": True}
    assert fake[-1][0:2] == ("PUT", "/api/v1/keepers/capture/" + "sha256:" + "a" * 64)
    assert fake[-1][2] == {"station": "Deck", "captured_at": "2026-09-01T07:00"}
    assert app.unstar_capture("sha256:" + "a" * 64) == {"ok": True, "starred": False}
    assert app.keeper_assets() == {"ok": True, "assets": ["sha256:" + "a" * 64]}


def test_unknown_asset_is_404(fake):
    with pytest.raises(HTTPException) as e:
        app.star_capture("sha256:" + "z" * 64)
    assert e.value.status_code == 404 and fake == []


def test_missing_config_is_502(monkeypatch):
    from fetchers import common
    monkeypatch.setattr(common, "load_config", lambda: (_ for _ in ()).throw(FileNotFoundError("nope")))
    with pytest.raises(HTTPException) as e:
        app._keepers_call("GET", "/api/v1/keepers/ids")
    assert e.value.status_code == 502


def test_hoseserv_returning_none_is_502(monkeypatch):
    from fetchers import common
    from hoseid import hoseserv
    monkeypatch.setattr(common, "load_config",
                        lambda: {"alerts": {"hoseflow_url": "https://127.0.0.1:8000/x",
                                            "hoseflow_api_key": "k"}})
    monkeypatch.setattr(hoseserv, "request", lambda *a, **kw: None)
    with pytest.raises(HTTPException) as e:
        app._keepers_call("GET", "/api/v1/keepers/ids")
    assert e.value.status_code == 502


def _patch_config(monkeypatch, cfg):
    from fetchers import common
    monkeypatch.setattr(common, "load_config", lambda: cfg)


def test_missing_api_key_is_502(monkeypatch):
    _patch_config(monkeypatch, {"alerts": {"hoseflow_url": "https://127.0.0.1:8000/x"}})
    with pytest.raises(HTTPException) as e:
        app._keepers_call("GET", "/api/v1/keepers/ids")
    assert e.value.status_code == 502


def test_bad_response_json_is_502(monkeypatch):
    from hoseid import hoseserv
    _patch_config(monkeypatch, {"alerts": {"hoseflow_url": "https://127.0.0.1:8000/x",
                                           "hoseflow_api_key": "k"}})
    class Bad:
        def json(self): raise ValueError("not json")
    monkeypatch.setattr(hoseserv, "request", lambda *a, **kw: Bad())
    with pytest.raises(HTTPException) as e:
        app._keepers_call("GET", "/api/v1/keepers/ids")
    assert e.value.status_code == 502


def test_keeper_assets_returns_hoseserv_json(monkeypatch):
    from hoseid import hoseserv
    _patch_config(monkeypatch, {"alerts": {"hoseflow_url": "https://127.0.0.1:8000/x",
                                           "hoseflow_api_key": "k"}})
    seen = {}
    def fake_request(method, url, key, **kw):
        seen.update(method=method, url=url, key=key, kw=kw)
        return Resp({"ids": [1], "assets": ["sha256:" + "a" * 64]})
    monkeypatch.setattr(hoseserv, "request", fake_request)
    assert app.keeper_assets() == {"ok": True, "assets": ["sha256:" + "a" * 64]}
    assert (seen["method"], seen["url"]) == ("GET", "https://127.0.0.1:8000/api/v1/keepers/ids")
    assert seen["key"] == "k" and seen["kw"]["timeout"] == 5


def test_unstar_unknown_asset_is_404_and_never_calls(fake):
    with pytest.raises(HTTPException) as e:
        app.unstar_capture("sha256:" + "z" * 64)
    assert e.value.status_code == 404 and fake == []


def test_star_propagates_502_without_stubbing_keeper_call(monkeypatch):
    # The full path: real _keepers_call, fake config + fake hoseserv.request
    # returning None (hoseserv down) — star must surface 502, not succeed.
    from fetchers import common
    from hoseid import hoseserv
    monkeypatch.setattr(app, "all_images",
                        lambda: {"sha256:" + "a" * 64: {"station": "Deck",
                                                         "captured_at": "2026-09-01T07:00"}})
    monkeypatch.setattr(common, "load_config",
                        lambda: {"alerts": {"hoseflow_url": "https://127.0.0.1:8000/x",
                                            "hoseflow_api_key": "k"}})
    monkeypatch.setattr(hoseserv, "request", lambda *a, **kw: None)
    with pytest.raises(HTTPException) as e:
        app.star_capture("sha256:" + "a" * 64)
    assert e.value.status_code == 502 and "not saved" in e.value.detail


def test_star_sends_the_contract_request(monkeypatch):
    from hoseid import hoseserv
    asset = "sha256:" + "a" * 64
    _patch_config(monkeypatch, {"alerts": {"hoseflow_url": "https://127.0.0.1:8000/x",
                                           "hoseflow_api_key": "k"}})
    monkeypatch.setattr(app, "all_images", lambda: {asset: {
        "station": "Deck", "captured_at": "2026-09-01T07:00"}})
    seen = []
    monkeypatch.setattr(hoseserv, "request", lambda method, url, key, **kw:
                        seen.append((method, url, key, kw["json"], kw["timeout"])) or Resp({}))
    app.star_capture(asset)
    app.unstar_capture(asset)
    url = "https://127.0.0.1:8000/api/v1/keepers/capture/" + asset
    assert seen == [("PUT", url, "k", {"station": "Deck", "captured_at": "2026-09-01T07:00"}, 5),
                    ("DELETE", url, "k", None, 5)]


def test_page_tag_lists_match_the_server():
    # the page's own keys (l = star) stay free, and its no-sighting tags are
    # exactly those the wildlife sync skips
    import json
    import re
    from scripts.sync_wildlife_log import ANIMAL_TAGS
    assert "l" not in {key for _, key in app.PRESET_TAGS}
    page = (app.STATIC / "index.html").read_text()
    listed = json.loads(re.search(r"NO_SIGHTING = (\[.*?\])", page)[1].replace("'", '"'))
    assert set(listed) == {tag for tag, _ in app.PRESET_TAGS} - ANIMAL_TAGS
