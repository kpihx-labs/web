"""Native HTTP API contract: live search, strict SSRF guard and every endpoint."""

import asyncio
import ipaddress
import socket
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from k_web import cli, research, serve
from k_web.diagnostics import capabilities_payload
from k_web.models import SearchResult
from k_web.ssrf import GuardedSession, SSRFError, assert_public_url, is_blocked_ip

PUBLIC_IP = "93.184.216.34"
BLOCKED_URLS = (
    "http://127.0.0.1/secret",
    "http://127.255.255.254/admin",
    "http://[::1]/secret",
    "http://100.82.95.70/",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1/",
    "http://172.16.0.1/",
    "http://192.168.1.1/",
    "http://[fc00::1]/",
    "http://[fe80::1]/",
    "http://localhost/secret",
    "http://user:pass@example.org/",
    "file:///etc/passwd",
    "ftp://example.org/file",
)


@pytest.fixture
def client():
    return TestClient(serve.app)


@pytest.fixture
def no_network(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("network request attempted after SSRF guard")

    monkeypatch.setattr("requests.Session.get", fail)


def _dns(monkeypatch, mapping=None):
    def getaddrinfo(host, port, **kwargs):
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            address = mapping[host] if mapping and host in mapping else PUBLIC_IP
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port or 80))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return getaddrinfo


def _sample_result():
    return SearchResult(
        title="Fixture title",
        url="https://example.org/page",
        snippet="Fixture snippet",
        source="searxng:bing",
        engine="bing",
        category="surface",
        timestamp="2026-01-01T00:00:00+00:00",
        score=1.0,
        engines=["bing"],
        provider_fields={"engine": "bing"},
        extracted_emails=[],
        extracted_phones=[],
    )


@pytest.mark.parametrize("url", BLOCKED_URLS)
@pytest.mark.parametrize("endpoint", ("/fetch", "/crawl"))
def test_ssrf_blocks_private_targets_before_any_request(
    client, no_network, url, endpoint
):
    response = client.post(endpoint, json={"url": url})
    assert response.status_code in (400, 403)
    assert (
        "refused" in response.json()["detail"].lower()
        or "blocked" in response.json()["detail"].lower()
    )


@pytest.mark.parametrize(
    "address",
    (
        "127.0.0.1",
        "100.82.95.70",
        "169.254.169.254",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.0.1",
        "::1",
        "fe80::1",
        "fc00::dead",
        "::ffff:127.0.0.1",
        "0.0.0.0",
    ),
)
def test_dns_resolution_to_blocked_ranges_is_refused(monkeypatch, address):
    _dns(monkeypatch, {"lookup.example": address})
    assert is_blocked_ip(address)
    with pytest.raises(SSRFError, match="Blocked"):
        assert_public_url("https://lookup.example/page")


def test_redirect_to_loopback_is_blocked_before_second_request(client, monkeypatch):
    _dns(monkeypatch, {"public.example": PUBLIC_IP, "localhost": "127.0.0.1"})
    calls = []

    def fake_get(session, url, **kwargs):
        calls.append(url)
        assert url == "https://public.example/start"
        return SimpleNamespace(
            is_redirect=True,
            headers={"Location": "http://127.0.0.1/private"},
            status_code=302,
            close=lambda: None,
        )

    monkeypatch.setattr("requests.Session.get", fake_get)
    response = client.post("/fetch", json={"url": "https://public.example/start"})
    assert response.status_code == 403
    assert len(calls) == 1


@pytest.mark.parametrize("address", ("127.0.0.1", "100.82.95.70", "169.254.169.254"))
def test_crawl_never_invokes_crawler_for_blocked_seed(
    client, no_network, monkeypatch, address
):
    _dns(monkeypatch, {"seed.example": address})

    def fail(*args, **kwargs):
        pytest.fail("crawl invoked on blocked target")

    monkeypatch.setattr(serve, "crawl_site", fail)
    response = client.post(
        "/crawl", json={"url": "https://seed.example/page", "max_pages": 2, "depth": 1}
    )
    assert response.status_code == 403


def test_health_full_and_lite_modes(client, monkeypatch):
    async def ready():
        return True

    monkeypatch.setattr(serve, "_searxng_available", ready)
    monkeypatch.setattr(serve.shutil, "which", lambda name: f"/usr/bin/{name}")
    body = client.get("/health").json()
    assert body == {
        "status": "ok",
        "mode": "full",
        "searxng": True,
        "songrec": True,
        "ffmpeg": True,
    }

    async def unavailable():
        return False

    monkeypatch.setattr(serve, "_searxng_available", unavailable)
    body = client.get("/health").json()
    assert body["mode"] == "lite" and body["searxng"] is False


def test_capabilities_match_cli_payload(client, monkeypatch):
    async def offline():
        return None

    monkeypatch.setattr(serve, "_searxng_config", offline)
    body = client.get("/capabilities").json()
    base = capabilities_payload()
    assert all(body[key] == value for key, value in base.items())
    assert body["options"]["search"]["discovery"] == "fallback"
    assert set(serve.FALLBACK_SEARCH_CATEGORIES).issubset(
        body["options"]["search"]["categories"]
    )


def test_capabilities_discover_live_options_and_exact_schema(client, monkeypatch):
    async def live_config():
        return {
            "engines": [
                {"name": "bing", "enabled": True, "categories": ["general", "news"]},
                {"name": "duckduckgo", "enabled": True, "categories": ["general"]},
                {"name": "disabled-engine", "enabled": False, "categories": ["music"]},
            ],
            "categories": [
                "general",
                "images",
                "news",
                "science",
                "it",
                "files",
                "videos",
                "music",
            ],
        }

    monkeypatch.setattr(serve, "_searxng_config", live_config)
    monkeypatch.setattr(
        serve.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"songrec", "ffmpeg"} else None,
    )
    body = client.get("/capabilities").json()
    assert set(body["options"]) == set(serve.GUIDANCE)
    assert all("guidance" in section for section in body["options"].values())
    search = body["options"]["search"]
    assert search["discovery"] == "live" and search["detail"] is None
    assert search["categories"] == ["general", "news"]
    assert search["active_engines_count"] == 2
    assert search["total_engines_count"] == 3
    assert search["top_engines"] == ["bing", "duckduckgo"]
    assert search["languages"] == ["auto", "en", "fr", "de", "es"]
    assert search["time_ranges"] == ["", "day", "week", "month", "year"]

    audio = body["options"]["audio"]
    assert [mode["value"] for mode in audio["modes"]] == ["recording", "hum"]
    assert "best-effort" in audio["modes"][1]["description"].lower()
    assert audio["songrec"] is True and audio["ffmpeg"] is True
    assert audio["defaults"] == {"offset": 0, "duration": 12}

    actions = body["options"]["map"]["actions"]
    assert set(actions) == {"search", "query", "route"}
    assert actions["search"]["fields"] == ["query", "limit"]
    assert actions["query"]["fields"] == ["query"]
    assert actions["route"]["fields"] == ["vertices", "profile", "params"]
    assert actions["search"]["aliases"]["query"] == ["q"]
    assert actions["query"]["aliases"]["query"] == ["q"]
    assert actions["route"]["aliases"]["vertices"] == ["points"]

    for name in ("fetch", "crawl", "archive"):
        assert "DNS" in body["options"][name]["ssrf"]
    assert body["options"]["similar"]["method"] == serve.SIMILAR_METHOD

    schema = body["schema"]
    assert set(schema) == {
        "search",
        "fetch",
        "crawl",
        "audio",
        "map",
        "archive",
        "similar",
    }
    assert set(schema["search"]["fields"]) == set(serve.SearchRequest.model_fields)
    assert set(schema["fetch"]["fields"]) == {"url", "selector"}
    assert set(schema["crawl"]["fields"]) == {"url", "max_pages", "depth"}
    assert set(schema["archive"]["fields"]) == {"url"}
    assert set(schema["similar"]["fields"]) == {"query", "limit", "engines"}
    assert set(schema["audio"]["fields"]) == {"file", "offset", "duration", "mode"}
    assert set(schema["map"]["fields"]) == {"action", "params"}
    assert schema["map"]["actions"] == actions
    assert schema["search"]["choices"]["categories"] == search["categories"]
    assert schema["search"]["choices"]["time_range"] == search["time_ranges"]

    engines = client.get("/engines").json()
    assert engines["state"] == "live"
    assert engines["active_engines_count"] == 2
    assert engines["top_engines"] == ["bing", "duckduckgo"]
    assert engines["engines_by_category"]["news"] == ["bing"]


def test_capabilities_guidance_covers_every_section(client, monkeypatch):
    async def offline():
        return None

    monkeypatch.setattr(serve, "_searxng_config", offline)
    options = client.get("/capabilities").json()["options"]
    sections = {
        "search",
        "fetch",
        "crawl",
        "audio",
        "map",
        "archive",
        "similar",
    }
    assert set(options) == sections
    shape = {"summary", "when_to_use", "limitations", "speed_hint", "tips"}
    for name in sections:
        guidance = options[name]["guidance"]
        assert set(guidance) >= shape
        assert all(
            isinstance(guidance[key], str) and guidance[key] for key in shape - {"tips"}
        )
        assert isinstance(guidance["tips"], list) and len(guidance["tips"]) >= 3
        assert all(isinstance(tip, str) and tip for tip in guidance["tips"])

    def text(name):
        return " ".join(
            [options[name]["guidance"][key] for key in shape - {"tips"}]
            + options[name]["guidance"]["tips"]
        ).lower()

    search = text("search")
    assert "searxng" in search and "cache" in search
    assert "categories" in search and "time_range" in search and "lang" in search

    fetch = text("fetch")
    assert "ssrf" in fetch and "javascript" in fetch and "browser" in fetch
    assert "loopback" in fetch and "private" in fetch and "tailnet" in fetch

    crawl = text("crawl")
    assert "robots" in crawl and "ssrf" in crawl and "bounded" in crawl

    audio = text("audio")
    assert "shazam" in audio and "songrec" in audio and "ffmpeg" in audio
    assert "recording" in audio and "hum" in audio and "5-12" in audio
    assert "paid" in audio and "best-effort" in audio

    archive = text("archive")
    assert "wayback" in archive and "snapshot" in archive and "ssrf" in archive

    similar = text("similar")
    assert "lexical" in similar and "semantic" in similar

    map_actions = options["map"]["guidance"]["actions"]
    assert set(map_actions) == {"search", "query", "route"}
    for body in map_actions.values():
        assert set(body) == shape
        assert all(isinstance(body[key], str) and body[key] for key in shape - {"tips"})
        assert isinstance(body["tips"], list) and body["tips"]
    assert (
        "nominatim"
        in " ".join(
            [map_actions["search"][key] for key in shape - {"tips"}]
            + map_actions["search"]["tips"]
        ).lower()
    )
    assert (
        "overpass ql"
        in " ".join(
            [map_actions["query"][key] for key in shape - {"tips"}]
            + map_actions["query"]["tips"]
        ).lower()
    )
    route = " ".join(
        [map_actions["route"][key] for key in shape - {"tips"}]
        + map_actions["route"]["tips"]
    ).lower()
    assert "brouter" in route and "vertices" in route and "profile" in route


def test_engines_degrades_gracefully_without_backend(client, monkeypatch):
    async def offline():
        return None

    monkeypatch.setattr(serve, "_searxng_config", offline)
    response = client.get("/engines")
    assert response.status_code == 200
    data = response.json()
    assert data["state"] == "degraded"
    assert data["discovery"] == "fallback"
    assert data["active_engines_count"] == 0
    assert set(serve.FALLBACK_SEARCH_CATEGORIES).issubset(data["categories"])


def test_search_passes_discovered_categories_and_time_range(client, monkeypatch):
    calls = []

    async def fake_search(query, **kwargs):
        calls.append((query, kwargs))
        return {"results": [], "cache": {"state": "disabled"}}

    monkeypatch.setattr(serve, "search_web", fake_search)
    response = client.post(
        "/search",
        json={"query": "fixture", "categories": "news", "time_range": "week"},
    )
    assert response.status_code == 200
    assert calls[0][1]["categories"] == "news"
    assert calls[0][1]["params"] == {"time_range": "week"}
    assert (
        client.post(
            "/search", json={"query": "fixture", "time_range": "century"}
        ).status_code
        == 400
    )


def test_search_is_always_live_without_result_cache(client, monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    calls = []

    class FakeSearcher:
        unresponsive_engines = []

        def __init__(self, *args, **kwargs):
            pass

        async def get_engines(self):
            return {
                "engines": [
                    {
                        "name": "bing",
                        "enabled": True,
                        "categories": ["general"],
                        "paging": True,
                    }
                ]
            }

        async def search(self, query, **kwargs):
            calls.append((query, kwargs))
            return [_sample_result()]

    monkeypatch.setattr(research, "SurfaceSearcher", FakeSearcher)
    payload = {
        "query": "fixture query",
        "pages": 1,
        "limit": 10,
        "lang": "en",
        "engines": "bing",
    }
    first = client.post("/search", json=payload)
    second = client.post("/search", json=payload)
    assert first.status_code == 200 and second.status_code == 200
    assert len(calls) == 2
    assert calls[0][0] == "fixture query"
    assert calls[0][1]["language"] == "en"
    data = first.json()
    assert data["results"][0]["url"] == "https://example.org/page"
    assert data["cache"] == {
        "state": "disabled",
        "age_seconds": 0,
        "live_request": True,
        "disk_persistence": False,
    }
    assert not cache.exists()


def test_search_rejects_invalid_budgets(client):
    assert client.post("/search", json={"query": "x", "pages": 0}).status_code == 400
    assert client.post("/search", json={"query": "x", "limit": -1}).status_code == 400


def test_fetch_extracts_html_and_css_selector(client, monkeypatch):
    _dns(monkeypatch)
    body = b"<html><title>Fixture</title><article><h2>Headline</h2><p>Body text</p></article></html>"

    def fake_get(session, url, **kwargs):
        return SimpleNamespace(
            is_redirect=False,
            headers={"Content-Type": "text/html"},
            status_code=200,
            iter_content=lambda size: iter([body]),
            close=lambda: None,
        )

    monkeypatch.setattr("requests.Session.get", fake_get)
    response = client.post(
        "/fetch", json={"url": "https://example.org/page", "selector": "article h2"}
    )
    assert response.status_code == 200
    data = response.json()
    assert data["title"] == "Fixture"
    assert data["selected_text"] == ["Headline"]
    assert "Body text" in data["text"]


def test_crawl_passes_guarded_session_and_budgets(client, monkeypatch):
    _dns(monkeypatch)
    captured = {}

    def fake_crawl(url, session, **kwargs):
        captured.update(url=url, session=session, kwargs=kwargs)
        return {"seed": url, "pages": [], "errors": [], "partial": False}

    monkeypatch.setattr(serve, "crawl_site", fake_crawl)
    response = client.post(
        "/crawl", json={"url": "https://example.org/docs", "max_pages": 3, "depth": 2}
    )
    assert response.status_code == 200
    assert isinstance(captured["session"], GuardedSession)
    assert captured["kwargs"]["max_pages"] == 3 and captured["kwargs"]["depth"] == 2


def test_audio_returns_structured_shazam_fields(client, monkeypatch, tmp_path):
    calls = {}
    written = []

    def fake_identify(path, **kwargs):
        calls.update(kwargs)
        written.append(path.read_bytes())
        return {
            "requested_offset": kwargs["offset"],
            "provider": "songrec",
            "mode": kwargs["mode"],
            "matched": True,
            "result": {
                "track": {
                    "title": "Fixture Track",
                    "artist": {"name": "Fixture Artist"},
                    "album": {
                        "name": "Fixture Album",
                        "cover_art": "https://example.org/cover.jpg",
                    },
                }
            },
            "partial": False,
            "capability": "Original-recording fingerprint",
        }

    monkeypatch.setattr(serve, "identify_audio", fake_identify)
    response = client.post(
        "/audio",
        files={"file": ("excerpt.mp3", b"RIFF-fixture-bytes", "audio/mpeg")},
        data={"offset": "4", "duration": "9", "mode": "recording"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["title"] == "Fixture Track"
    assert data["artist"] == "Fixture Artist"
    assert data["album"] == "Fixture Album"
    assert data["cover"] == "https://example.org/cover.jpg"
    assert data["match"] is True
    assert data["raw"]["track"]["title"] == "Fixture Track"
    assert calls == {"offset": 4.0, "duration": 9.0, "mode": "recording"}
    assert written == [b"RIFF-fixture-bytes"]
    assert list(tmp_path.iterdir()) == []

    assert (
        client.post(
            "/audio",
            files={"file": ("a.wav", b"data", "audio/wav")},
            data={"mode": "bogus"},
        ).status_code
        == 400
    )


def test_audio_no_match_returns_explicit_false(client, monkeypatch):
    monkeypatch.setattr(
        serve,
        "identify_audio",
        lambda path, **kwargs: {
            "matched": False,
            "result": {},
            "mode": kwargs["mode"],
            "provider": "songrec",
            "partial": kwargs["mode"] == "hum",
        },
    )
    response = client.post("/audio", files={"file": ("a.wav", b"data", "audio/wav")})
    assert response.status_code == 200
    data = response.json()
    assert data["match"] is False and data["raw"] == {}
    assert data["title"] is None and data["artist"] is None


@pytest.mark.parametrize(
    "action,payload,expected",
    (
        (
            "search",
            {"query": "fixture place", "limit": 2},
            ("search", "fixture place", {"limit": 2}),
        ),
        (
            "query",
            {"q": "[out:json];node(1,2,3,4);out;"},
            ("query", "[out:json];node(1,2,3,4);out;", {}),
        ),
        (
            "route",
            {"vertices": [["1", "2"], "Fixture Town"], "profile": "trekking"},
            ("route", [["1", "2"], "Fixture Town"], None),
        ),
    ),
)
def test_map_actions(client, monkeypatch, action, payload, expected):
    calls = []

    class FakeMaps:
        def __init__(self, options):
            pass

        def search(self, query, params):
            calls.append(("search", query, params))
            return [{"lat": "1", "lon": "2"}]

        def query(self, text, params):
            calls.append(("query", text, params))
            return {"elements": []}

        def route(self, vertices, profile, params):
            calls.append(("route", vertices, {"profile": profile, **params}))
            return {"features": []}

    monkeypatch.setattr(serve, "Maps", FakeMaps)
    response = client.post("/map", json={"action": action, "params": payload})
    assert response.status_code == 200
    data = response.json()
    assert data["attribution"] == "OpenStreetMap contributors / ODbL"
    assert calls[0][0] == expected[0]
    if action != "route":
        assert calls[0][1:] == expected[1:]


def test_map_rejects_unknown_action(client):
    assert client.post("/map", json={"action": "reverse"}).status_code == 400


def test_archive_uses_wayback_and_blocks_private_url(client, monkeypatch):
    _dns(monkeypatch)
    requests_seen = []

    class FakeSession:
        def __init__(self, seed):
            pass

        def get(self, url):
            requests_seen.append(url)
            return url, "application/json", b'{"archived_snapshots":{}}'

    monkeypatch.setattr(serve, "Session", FakeSession)
    response = client.post("/archive", json={"url": "https://example.org/report.pdf"})
    assert response.status_code == 200
    assert "archive.org/wayback/available" in requests_seen[0]
    assert (
        urlsplit(requests_seen[0]).query == "url=https%3A%2F%2Fexample.org%2Freport.pdf"
    )
    assert response.json()["requested_url"] == "https://example.org/report.pdf"
    assert "closest snapshot" in response.json()["qualification"]
    assert (
        client.post("/archive", json={"url": "file:///etc/passwd"}).status_code == 403
    )


def test_similar_derives_lexical_alternatives_query(client, monkeypatch):
    seen = []

    async def fake_search(query, **kwargs):
        seen.append(query)
        return {"results": [], "cache": {"state": "disabled"}}

    monkeypatch.setattr(serve, "search_web", fake_search)
    response = client.post("/similar", json={"query": "example.org"})
    assert response.status_code == 200
    assert seen == ['"example.org" alternatives']
    assert "not semantic similarity" in response.json()["method"]


def test_cli_serve_options_and_dispatch(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        serve, "run", lambda host, port: captured.update(host=host, port=port)
    )
    result = CliRunner().invoke(
        cli.app, ["serve", "--host", "127.0.0.1", "--port", "11441"]
    )
    assert result.exit_code == 0
    assert captured == {"host": "127.0.0.1", "port": 11441}
    assert CliRunner().invoke(cli.app, ["serve", "--port", "70000"]).exit_code != 0
    help_text = CliRunner().invoke(cli.app, ["serve", "--help"]).stdout
    assert "--host" in help_text and "--port" in help_text and "11441" in help_text


def test_serve_health_probe_handles_backend_failure(monkeypatch):
    from k_web.backend import BackendError

    async def fail(*args, **kwargs):
        raise BackendError("BACKEND_UNREACHABLE", "http://127.0.0.1:8081", "refused")

    monkeypatch.setattr(
        serve, "SurfaceSearcher", lambda: SimpleNamespace(attempts=3, request=fail)
    )
    assert asyncio.run(serve._searxng_available()) is False


def test_ssrf_unit_guard_allows_public_ip(monkeypatch):
    _dns(monkeypatch)
    scheme, addresses = assert_public_url("https://example.org/page")
    assert scheme == "https" and addresses == [PUBLIC_IP]
