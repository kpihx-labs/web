"""Native local HTTP API exposing the unified web capabilities at root paths."""

import asyncio
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from . import __version__
from .audio import identify as identify_audio
from .backend import BackendError, SurfaceSearcher
from .diagnostics import capabilities_payload
from .http import Session, WebError
from .maps import Maps
from .research import crawl as crawl_site
from .research import search as search_web
from .ssrf import GuardedSession, SSRFError, assert_public_url
from .user_config import settings

MAX_AUDIO_BYTES = 50_000_000
WAYBACK_QUALIFICATION = "A closest snapshot is not an exhaustive history or proof of identical document bytes"
MAP_ATTRIBUTION = "OpenStreetMap contributors / ODbL"

AUDIO_FILE = File(...)
AUDIO_OFFSET = Form(0)
AUDIO_DURATION = Form(12)
AUDIO_MODE = Form("recording")

app = FastAPI(title="web native API", version=__version__)


class SearchRequest(BaseModel):
    query: str
    pages: int = 1
    limit: int = 10
    lang: str | None = None
    engines: str | None = None


class FetchRequest(BaseModel):
    url: str
    selector: str | None = None


class CrawlRequest(BaseModel):
    url: str
    max_pages: int = 5
    depth: int = 1


class MapRequest(BaseModel):
    action: str
    params: dict = Field(default_factory=dict)


class UrlRequest(BaseModel):
    url: str


class SimilarRequest(BaseModel):
    query: str
    limit: int = 10
    engines: str | None = None


def create_app() -> FastAPI:
    return app


def _error(error: Exception, *, upstream: bool = False) -> HTTPException:
    text = str(error)
    blocked = (
        isinstance(error, SSRFError)
        or "Private/local destination refused" in text
        or "Only credential-free HTTP(S) URLs are accepted" in text
        or "Credential-bearing URLs are refused" in text
    )
    return HTTPException(
        status_code=403 if blocked else 502 if upstream else 400,
        detail=text,
    )


async def _searxng_available() -> bool:
    try:
        searcher = SurfaceSearcher()
        searcher.attempts = 1
        data = await searcher.request("/config", timeout=2.0)
        return isinstance(data, dict) and bool(data.get("engines"))
    except (BackendError, ValueError, OSError):
        return False


@app.get("/health")
def health():
    searxng = asyncio.run(_searxng_available())
    songrec = bool(shutil.which("songrec"))
    ffmpeg = bool(shutil.which("ffmpeg"))
    return {
        "status": "ok",
        "mode": "full" if searxng and songrec and ffmpeg else "lite",
        "searxng": searxng,
        "songrec": songrec,
        "ffmpeg": ffmpeg,
    }


@app.get("/capabilities")
def capabilities():
    return capabilities_payload()


@app.post("/search")
def search(request: SearchRequest):
    if request.pages < 1 or request.limit < 0:
        raise HTTPException(
            status_code=400, detail="pages must be positive and limit nonnegative"
        )
    try:
        return asyncio.run(
            search_web(
                request.query,
                pages=request.pages,
                limit=request.limit,
                language=request.lang or "all",
                engines=request.engines,
                persist=False,
            )
        )
    except (WebError, BackendError, ValueError, TimeoutError) as error:
        raise _error(error, upstream=True) from None


@app.post("/fetch")
def fetch(request: FetchRequest):
    try:
        assert_public_url(request.url)
        record, body = GuardedSession(request.url).fetch(request.url)
        if request.selector:
            if "html" not in record["mime"]:
                raise WebError("CSS inspection requires HTML")
            from bs4 import BeautifulSoup

            record["selected_text"] = [
                node.get_text(" ", strip=True)
                for node in BeautifulSoup(body, "html.parser").select(request.selector)
            ]
        record["partial"] = record["access_state"] not in {"ok", "binary"}
        return record
    except (SSRFError, WebError, ValueError, OSError) as error:
        raise _error(error) from None


@app.post("/crawl")
def crawl(request: CrawlRequest):
    try:
        assert_public_url(request.url)
        return crawl_site(
            request.url,
            GuardedSession(request.url),
            max_pages=request.max_pages,
            depth=request.depth,
            delay=0.0,
        )
    except (SSRFError, WebError, ValueError, OSError) as error:
        raise _error(error) from None


@app.post("/audio")
async def audio(
    file: UploadFile = AUDIO_FILE,
    offset: float = AUDIO_OFFSET,
    duration: float = AUDIO_DURATION,
    mode: str = AUDIO_MODE,
):
    if mode not in {"recording", "hum"}:
        raise HTTPException(status_code=400, detail="mode must be recording or hum")
    if (
        not math.isfinite(offset)
        or offset < 0
        or not math.isfinite(duration)
        or duration <= 0
    ):
        raise HTTPException(
            status_code=400,
            detail="offset must be finite/nonnegative and duration finite/positive",
        )
    suffix = Path(file.filename or "").suffix
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix):
        suffix = ".bin"
    data = await file.read(MAX_AUDIO_BYTES + 1)
    await file.close()
    if not data or len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(
            status_code=400, detail="Audio upload is empty or exceeds the size budget"
        )
    with tempfile.TemporaryDirectory(prefix="web-api-audio-") as folder:
        sample = Path(folder) / ("sample" + suffix)
        sample.write_bytes(data)
        try:
            result = await asyncio.to_thread(
                identify_audio, sample, offset=offset, duration=duration, mode=mode
            )
        except (
            WebError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
        ) as error:
            raise _error(error) from None
    raw: dict = result["result"] if isinstance(result.get("result"), dict) else {}
    candidate_track = raw.get("track")
    track: dict = candidate_track if isinstance(candidate_track, dict) else {}
    artist = track.get("artist")
    album = track.get("album")
    cover = track.get("cover_art") or track.get("cover")
    if isinstance(artist, dict):
        artist = artist.get("name")
    if isinstance(album, dict):
        cover = album.get("cover_art") or album.get("cover") or cover
        album = album.get("name")
    return {
        "title": track.get("title"),
        "artist": artist,
        "album": album,
        "cover": cover,
        "match": bool(result.get("matched")),
        "raw": raw,
        "provider": result.get("provider", "songrec"),
        "mode": result.get("mode", mode),
        "partial": result.get("partial", mode == "hum"),
        "capability": result.get("capability"),
    }


@app.post("/map")
def map_action(request: MapRequest):
    params = dict(request.params)
    maps = Maps(settings())
    try:
        if request.action in {"search", "query"}:
            query = params.pop("query", None)
            if query is None:
                query = params.pop("q", None)
            if not isinstance(query, str) or not query.strip():
                raise ValueError(
                    f"Map {request.action} requires a 'query' string in params"
                )
            result = (
                maps.search(query, params)
                if request.action == "search"
                else maps.query(query, params)
            )
            return {"result": result, "attribution": MAP_ATTRIBUTION}
        if request.action == "route":
            vertices = params.pop("vertices", None)
            if vertices is None:
                vertices = params.pop("points", None)
            profile = params.pop("profile", None)
            nested = params.pop("params", None)
            if nested is not None:
                if not isinstance(nested, dict):
                    raise ValueError("Nested map params must be a JSON object")
                params = {**nested, **params}
            if not isinstance(vertices, list):
                raise ValueError("Map route requires a 'vertices' list in params")
            return {
                "result": maps.route(vertices, profile, params),
                "attribution": MAP_ATTRIBUTION,
            }
        raise HTTPException(
            status_code=400, detail="action must be search, query or route"
        )
    except (ValueError, TypeError, OSError) as error:
        raise _error(error) from None


@app.post("/archive")
def archive(request: UrlRequest):
    try:
        assert_public_url(request.url)
        endpoint = "https://archive.org/wayback/available?" + urlencode(
            {"url": request.url}
        )
        _, _, body = Session(endpoint).get(endpoint)
        data = json.loads(body)
        return {
            "requested_url": request.url,
            "provider_response": data,
            "qualification": WAYBACK_QUALIFICATION,
        }
    except (SSRFError, WebError, ValueError, OSError) as error:
        raise _error(error) from None


@app.post("/similar")
def similar(request: SimilarRequest):
    target = request.query.strip()
    if not target:
        raise HTTPException(status_code=400, detail="query must name a site or domain")
    host = urlsplit(target if "://" in target else "https://" + target).hostname
    derived = f'"{host}" alternatives' if host else f'"{target}" alternatives'
    try:
        data = asyncio.run(
            search_web(
                derived,
                engines=request.engines,
                limit=request.limit,
                persist=False,
            )
        )
        data["method"] = "Lexical alternatives discovery, not semantic similarity"
        return data
    except (WebError, BackendError, ValueError, TimeoutError) as error:
        raise _error(error, upstream=True) from None


def run(host: str, port: int) -> None:
    """Start the local Uvicorn server; binding stays under CLI control."""
    uvicorn.run(app, host=host, port=port, log_level="info")
