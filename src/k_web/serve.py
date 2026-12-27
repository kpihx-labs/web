"""Native local HTTP API exposing the unified web capabilities at root paths."""

import asyncio
import json
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import UnionType
from typing import Union, get_args, get_origin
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
SSRF_SUMMARY = (
    "DNS-resolved egress guard before any request: HTTP(S) schemes only, no credentials, "
    "no localhost/.local/.internal hostnames and no loopback, private, CGNAT, link-local, "
    "ULA or other non-global IP answers; redirects and crawl links are revalidated. "
    "Best-effort guard, not a DNS-rebinding sandbox; keep the loopback bind behind an "
    "authenticated gateway."
)

FALLBACK_SEARCH_CATEGORIES = (
    "general",
    "images",
    "news",
    "science",
    "it",
    "files",
    "videos",
    "music",
)
SEARCH_LANGUAGES = ("auto", "en", "fr", "de", "es")
SEARCH_TIME_RANGES = ("", "day", "week", "month", "year")
TOP_ENGINES_LIMIT = 12
ENGINES_PER_CATEGORY_LIMIT = 10

AUDIO_MODES = {
    "recording": (
        "Fingerprint an original-recording excerpt; best-effort match against SongRec's "
        "fingerprint catalog, requiring both songrec and ffmpeg."
    ),
    "hum": (
        "Best-effort humming attempt using SongRec's fingerprint matcher, not a melody "
        "recognizer or transcription service; matches are unreliable and partial."
    ),
}
SIMILAR_METHOD = "Lexical alternatives discovery, not semantic similarity"
MAP_ACTION_SCHEMAS = {
    "search": {
        "fields": ["query", "limit"],
        "required": ["query"],
        "aliases": {"query": ["q"]},
        "notes": (
            "query is a place/text string (q also accepted); limit and any extra params "
            "are forwarded to the geocoder."
        ),
    },
    "query": {
        "fields": ["query"],
        "required": ["query"],
        "aliases": {"query": ["q"]},
        "notes": (
            "query carries the Overpass QL text (q also accepted); extra params are "
            "forwarded to Overpass. 'overpass_ql' is not a recognized field."
        ),
    },
    "route": {
        "fields": ["vertices", "profile", "params"],
        "required": ["vertices"],
        "aliases": {"vertices": ["points"]},
        "notes": (
            "vertices is an ordered list of at least two place strings or "
            "[longitude, latitude] pairs (points also accepted); origin/destination must "
            "be supplied as vertices. profile defaults to the configured route profile; "
            "nested params are merged into router query parameters."
        ),
    },
}


def _guidance(summary, when_to_use, limitations, speed_hint, tips, **extra):
    """Single structured self-documenting guidance shape for every capability."""
    return {
        "summary": summary,
        "when_to_use": when_to_use,
        "limitations": limitations,
        "speed_hint": speed_hint,
        "tips": list(tips),
        **extra,
    }


GUIDANCE = {
    "search": _guidance(
        summary=(
            "Live multi-engine SearXNG metasearch over indexed sources; no persistent "
            "search result cache is ever read or written."
        ),
        when_to_use=(
            "Discover public candidate URLs, titles and snippets across several search "
            "engines before fetching or comparing the actual documents."
        ),
        limitations=(
            "Results are candidates, not verified page content; coverage is never "
            "exhaustive and upstream CAPTCHA/429/rate limits can yield partial results. "
            "Queries pass through to each engine's own syntax; unknown engines fail, "
            "and a healthy engine catalogue does not prove every provider currently works."
        ),
        speed_hint=(
            "Usually a few seconds per page request within the 30s default timeout; "
            "extra pages and retries each take a separate budget."
        ),
        tips=[
            "Choose from the live 'categories', 'languages', 'time_ranges' and 'top_engines' choices in this options block; set categories='news', time_range='week' or lang='en' to narrow scope, with lang='auto' mapping to backend 'all'.",
            "Pass engines as a comma-separated exact name list from GET /engines; combine quotes, site:, filetype:, intitle:, OR and exclusions subject to each upstream engine's syntax.",
            "Raise 'pages' when you need deeper candidate collection; changing 'limit' only caps returned results after collection.",
            "Verify promising URLs with POST /fetch; a snippet is not proof of the page's content.",
        ],
    ),
    "fetch": _guidance(
        summary=(
            "Single static HTTP(S) HTML/document retrieval with MIME/access classification, "
            "optional CSS selection and a strict DNS-resolved SSRF guard."
        ),
        when_to_use=(
            "Read one public page or supported document (including CSS-selected text) "
            "after search, or inspect its extracted links and access state."
        ),
        limitations=(
            "Does not execute JavaScript, render the DOM or handle clicks/scroll/SPA "
            "loaders — use a real browser for JS-gated pages. An HTTP 200 login or "
            "interstitial page is not verified content. The SSRF guard allows HTTP(S) "
            "only without credentials and blocks localhost/.local/.internal plus "
            "loopback, private, CGNAT (Tailnet 100.64/10), link-local, ULA and other "
            "non-global DNS answers on the initial request and every redirect; it is "
            "a best-effort guard, not a DNS-rebinding sandbox."
        ),
        speed_hint=(
            "Typically sub-second to a few seconds for one request, bounded by the 30s "
            "timeout and 10 MB response cap."
        ),
        tips=[
            "Use 'selector' with a CSS expression on HTML responses to populate 'selected_text'; non-HTML responses reject selector inspection.",
            "Inspect 'access_state' and 'partial': transport success does not prove the requested content was read.",
            "For JS-gated or interactive authenticated pages, use a real browser independently; this endpoint never runs scripts or manages browser sessions.",
            "Private, loopback and Tailnet targets are refused before any request; never put credentials in 'url'.",
        ],
    ),
    "crawl": _guidance(
        summary=(
            "Bounded, robots-aware, paced, same-host static HTML crawling over the same "
            "DNS-resolved SSRF guard as /fetch."
        ),
        when_to_use=(
            "Explore linked static pages from one public seed when you need site "
            "structure or a small set of related documents in one pass."
        ),
        limitations=(
            "Static same-host links only: no JavaScript rendering, no cross-host "
            "following and no click/scroll/SPA loading. robots.txt is checked by "
            "default, and max_pages/depth cap attempted URLs rather than guaranteeing "
            "successful pages. The SSRF guard revalidates the seed, robots request and "
            "every discovered link, blocking private/loopback/Tailnet and other "
            "non-global addresses; authenticated GET can still have side effects."
        ),
        speed_hint=(
            "Seconds to tens of seconds depending on max_pages, depth, pacing and "
            "robots checks."
        ),
        tips=[
            "Start with max_pages=5 and depth=1, then raise budgets gradually within the site's robots policy and rate limits.",
            "Use /fetch for a single known URL and a real browser for JS-gated or click-driven navigation.",
            "Review 'errors', 'partial' and robots exclusions in the crawl manifest; a shortened frontier is an explicit boundary, not a silent failure.",
        ],
    ),
    "audio": _guidance(
        summary=(
            "Free Shazam fingerprinting via SongRec + FFmpeg on an uploaded original "
            "audio/video excerpt; no paid melody API, speech transcription or embeddings."
        ),
        when_to_use=(
            "Identify a commercial recording from a clean excerpt with mode='recording', "
            "or run a clearly qualified best-effort check with mode='hum'."
        ),
        limitations=(
            "Requires both songrec and ffmpeg (see options.audio.songrec/ffmpeg). "
            "'recording' matches SongRec's fingerprint catalog and is high accuracy on "
            "clean original audio; 'hum' sends hummed audio to the same fingerprint "
            "matcher and is best-effort only — no paid or reliable free melody "
            "recognition/transcription service is configured. Hum responses are "
            "explicitly partial and a non-match never proves the song is absent."
        ),
        speed_hint=(
            "A few seconds after upload for FFmpeg excerpt conversion plus SongRec "
            "lookup (60s/30s subprocess budgets), with a 50 MB upload cap."
        ),
        tips=[
            "For mode='recording', upload an original audio/video excerpt of roughly 5-12s with minimal noise or talk-over; use 'offset' to skip intros and 'duration' of 5-12 (default 12).",
            "Use mode='hum' only as a best-effort check on a clear hummed melody; never treat its match or non-match as conclusive.",
            "Check options.audio defaults and tool availability before uploading; missing songrec or ffmpeg fails explicitly.",
            "Inspect 'match', 'partial' and 'capability' in the response; this is fingerprint identification, not transcription or melody search.",
        ],
    ),
    "map": _guidance(
        summary=(
            "Provider-native geospatial actions over public OSM APIs: Nominatim "
            "geocoding ('search'), Overpass QL ('query') and BRouter routing ('route')."
        ),
        when_to_use=(
            "Resolve place names to coordinates, query OSM tags/features in a bounded "
            "area, or compute an ordered multi-vertex route without a Google Maps token."
        ),
        limitations=(
            "Uses configured provider endpoints only, with no Google token, reviews, "
            "live traffic or guaranteed opening_hours/accessibility; OSM data can be "
            "sparse or stale. Nominatim is rate-limited (about 1 req/s) with no "
            "persistent result cache, Overpass needs a bounded region/timeout, and "
            "route distance/time/ascent are estimates, not road or safety guarantees."
        ),
        speed_hint=(
            "Usually 1-5s for a geocode or short Overpass/route request, bounded by "
            "the 30s default timeout; multiple route vertices add geocoding calls."
        ),
        tips=[
            "Set action='search' with params={'query': 'place name', 'limit': 2} for OSM Nominatim geocoding ('q' alias accepted); extra params are forwarded to the geocoder.",
            "Set action='query' with Overpass QL in params['query'] (or 'q') for OSM features/tags; 'overpass_ql' is not a recognized field.",
            "Set action='route' with params={'vertices': [...]} (or 'points'): an ordered list of at least two place strings or [longitude, latitude] pairs, plus optional 'profile' and nested 'params'.",
            "Check 'attribution' and 'web_resolved_vertices'; keep Overpass regions/time bounded and observe public API rate limits.",
        ],
        actions={
            "search": _guidance(
                summary="OSM Nominatim place/text geocoding returning candidate coordinates and address details.",
                when_to_use="Turn a place name or address into coordinates before an Overpass query or route.",
                limitations=(
                    "Rate-limited public geocoder (about 1 req/s), no persistent result "
                    "cache, no autocomplete/bulk harvesting; candidate coordinates and "
                    "homonyms need inspection."
                ),
                speed_hint="Usually around 1-2s including shared geocoder pacing, bounded by the 30s timeout.",
                tips=[
                    "Put the place string in params['query'] (or 'q'); forward optional geocoder params such as 'limit', 'countrycodes' or 'addressdetails'.",
                    "Inspect returned coordinates/attribution rather than assuming the first candidate is the intended place.",
                ],
            ),
            "query": _guidance(
                summary="Raw Overpass QL execution against OSM features, tags and geometry.",
                when_to_use="Find tagged POIs or spatial relationships that address geocoding cannot answer.",
                limitations=(
                    "Requires valid bounded Overpass QL; unbounded queries can be "
                    "rejected or time out on shared servers. Tags such as opening_hours "
                    "may be absent or outdated, and no reviews/live traffic are provided."
                ),
                speed_hint="A few seconds for bounded queries; large regions can take tens of seconds or hit the 30s timeout.",
                tips=[
                    "Put Overpass QL in params['query'] (or 'q'); 'overpass_ql' is not recognized, and extra params go to Overpass.",
                    "Include an explicit [timeout:...] and a tight bbox/around radius to respect shared-server limits.",
                ],
            ),
            "route": _guidance(
                summary="BRouter ordered-vertex routing with resolved coordinates and provider-native GeoJSON.",
                when_to_use="Compute a path through an ordered list of two or more waypoints, optionally with place-name vertices.",
                limitations=(
                    "Requires at least two vertices; place names are geocoded through "
                    "Nominatim (rate-limited) and can hit homonyms. Profile/options "
                    "are provider-defined; estimates are not current road/safety guarantees."
                ),
                speed_hint="A few seconds for coordinate vertices; each named vertex adds a paced geocode call.",
                tips=[
                    "Supply vertices (or 'points') as an ordered list of place strings or [longitude, latitude] pairs; origin/destination belong in vertices.",
                    "Set 'profile' (default is the configured route profile) and pass router options such as 'alternativeidx' or 'format' in nested 'params'.",
                    "Inspect 'web_resolved_vertices' to verify every geocoded waypoint before trusting the path.",
                ],
            ),
        },
    ),
    "archive": _guidance(
        summary=(
            "Wayback Machine closest-snapshot availability lookup for a public HTTP(S) "
            "URL; no automatic page upload or archive crawl."
        ),
        when_to_use=(
            "Check whether a historical snapshot exists for a public URL and obtain "
            "its closest snapshot timestamp/URL."
        ),
        limitations=(
            "A closest snapshot is not an exhaustive history, archive search or proof "
            "of identical document bytes; recent, robots-excluded or never-archived "
            "URLs may have no snapshot. The requested URL is disclosed to archive.org, "
            "and the strict SSRF guard blocks private/loopback/Tailnet IPs and "
            "credential-bearing URLs before any request."
        ),
        speed_hint="Usually 1-3s for a single Wayback availability API call, bounded by the request timeout.",
        tips=[
            "Pass the full public URL in 'url'; the exact string is sent to archive.org/wayback/available.",
            "Treat archived_snapshots.closest as a proximity hint, then POST /fetch on the snapshot URL if you need its content.",
            "Never submit confidential or credential-bearing URLs; private/loopback/Tailnet targets are refused before any request.",
        ],
    ),
    "similar": _guidance(
        summary=(
            "Lexical alternatives discovery using a derived live search query; not "
            "semantic or embeddings similarity."
        ),
        when_to_use=(
            "Find candidate alternative sites or domains mentioned alongside a given "
            "site/domain via ordinary live search."
        ),
        limitations=(
            "Derives a quoted '<host> alternatives' query from 'query'; it does not "
            "verify equivalent capabilities, compute semantic similarity or guarantee "
            "exhaustive alternatives. Shares search's live no-cache behavior and "
            "upstream provider limits."
        ),
        speed_hint="Similar to a single-page /search call (a few seconds), bounded by the search timeout.",
        tips=[
            "Pass a site or domain in 'query'; 'limit' caps returned results and 'engines' takes exact comma-separated engine names.",
            "Treat hits as lexical candidates and verify them with POST /fetch; see options.similar.method and schema.similar.method_note.",
            "For capability equivalence or document overlap, compare retrieved content explicitly instead of relying on this endpoint.",
        ],
    ),
}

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
    categories: str | None = None
    time_range: str | None = None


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


async def _searxng_config():
    """Read the live SearXNG /config catalogue, or None when degraded."""
    try:
        searcher = SurfaceSearcher()
        searcher.attempts = 1
        data = await searcher.request("/config", timeout=2.0)
        return (
            data
            if isinstance(data, dict) and isinstance(data.get("engines"), list)
            else None
        )
    except Exception:
        # Capability discovery must never fail the API on a broken backend config.
        return None


def _annotation_name(annotation) -> str:
    if annotation is type(None):
        return "None"
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is UnionType or origin is Union:
        return " | ".join(_annotation_name(arg) for arg in args)
    name = getattr(origin or annotation, "__name__", str(origin or annotation))
    return (
        f"{name}[{', '.join(_annotation_name(arg) for arg in args)}]" if args else name
    )


def _field_specs(model):
    specs = {}
    for name, field in model.model_fields.items():
        if field.is_required():
            default = None
        elif field.default_factory is not None:
            default = field.default_factory()
        else:
            default = field.default
        specs[name] = {
            "type": _annotation_name(field.annotation),
            "required": field.is_required(),
            "default": default,
        }
    return specs


def _engine_options(config):
    """Derive search choices from /config, degrading to generic defaults."""
    if config is None:
        return {
            "discovery": "fallback",
            "detail": "SearXNG /config unavailable; serving generic fallback options",
            "categories": list(FALLBACK_SEARCH_CATEGORIES),
            "languages": list(SEARCH_LANGUAGES),
            "time_ranges": list(SEARCH_TIME_RANGES),
            "active_engines_count": 0,
            "total_engines_count": 0,
            "top_engines": [],
            "active_engines": [],
            "engines_by_category": {},
        }
    catalog = [row for row in config["engines"] if isinstance(row, dict)]
    active = [
        row
        for row in catalog
        if isinstance(row.get("name"), str)
        and row["name"]
        and row.get("enabled", not row.get("disabled", False))
    ]
    active_names = sorted({row["name"] for row in active})
    categories = sorted(
        {
            str(category)
            for row in active
            for category in (row.get("categories") or [])
            if isinstance(category, str) and category
        }
    )
    if not categories:
        categories = sorted(
            str(category)
            for category in (config.get("categories") or [])
            if isinstance(category, str) and category
        ) or list(FALLBACK_SEARCH_CATEGORIES)
    by_category = {
        category: sorted(
            {row["name"] for row in active if category in (row.get("categories") or [])}
        )[:ENGINES_PER_CATEGORY_LIMIT]
        for category in categories
    }
    return {
        "discovery": "live",
        "detail": None,
        "categories": categories,
        "languages": list(SEARCH_LANGUAGES),
        "time_ranges": list(SEARCH_TIME_RANGES),
        "active_engines_count": len(active_names),
        "total_engines_count": len(catalog),
        "top_engines": active_names[:TOP_ENGINES_LIMIT],
        "active_engines": active_names,
        "engines_by_category": by_category,
    }


def _live_engine_options():
    return _engine_options(asyncio.run(_searxng_config()))


def _options_payload(engines):
    options = {
        "search": {
            "discovery": engines["discovery"],
            "detail": engines["detail"],
            "categories": engines["categories"],
            "active_engines_count": engines["active_engines_count"],
            "total_engines_count": engines["total_engines_count"],
            "top_engines": engines["top_engines"],
            "top_engines_note": (
                "Alphabetical sample of active engines, not a usage ranking"
            ),
            "languages": engines["languages"],
            "language_aliases": {"auto": "all"},
            "time_ranges": engines["time_ranges"],
        },
        "audio": {
            "modes": [
                {"value": mode, "description": description}
                for mode, description in AUDIO_MODES.items()
            ],
            "songrec": bool(shutil.which("songrec")),
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "defaults": {
                "offset": AUDIO_OFFSET.default,
                "duration": AUDIO_DURATION.default,
            },
            "max_upload_bytes": MAX_AUDIO_BYTES,
        },
        "map": {"actions": MAP_ACTION_SCHEMAS, "attribution": MAP_ATTRIBUTION},
        "fetch": {"ssrf": SSRF_SUMMARY},
        "crawl": {"ssrf": SSRF_SUMMARY},
        "archive": {"ssrf": SSRF_SUMMARY, "qualification": WAYBACK_QUALIFICATION},
        "similar": {"method": SIMILAR_METHOD},
    }
    for section, data in options.items():
        data["guidance"] = GUIDANCE[section]
    return options


def _schema_payload(engines):
    return {
        "search": {
            "method": "POST",
            "path": "/search",
            "body": "json",
            "fields": _field_specs(SearchRequest),
            "choices": {
                "categories": engines["categories"],
                "lang": engines["languages"],
                "time_range": engines["time_ranges"],
            },
            "constraints": {
                "pages": "positive integer",
                "limit": "nonnegative integer",
                "lang": "language code or null; 'auto' maps to backend 'all'",
                "engines": "comma-separated engine names or null; unknown engines fail",
                "categories": "category name or null",
                "time_range": "one of '', day, week, month, year or null",
            },
        },
        "fetch": {
            "method": "POST",
            "path": "/fetch",
            "body": "json",
            "fields": _field_specs(FetchRequest),
            "ssrf": SSRF_SUMMARY,
        },
        "crawl": {
            "method": "POST",
            "path": "/crawl",
            "body": "json",
            "fields": _field_specs(CrawlRequest),
            "ssrf": SSRF_SUMMARY,
        },
        "audio": {
            "method": "POST",
            "path": "/audio",
            "body": "multipart/form-data",
            "fields": {
                "file": {"type": "UploadFile", "required": True},
                "offset": {
                    "type": "float",
                    "required": False,
                    "default": AUDIO_OFFSET.default,
                    "constraint": "finite and nonnegative",
                },
                "duration": {
                    "type": "float",
                    "required": False,
                    "default": AUDIO_DURATION.default,
                    "constraint": "finite and positive",
                },
                "mode": {
                    "type": "str",
                    "required": False,
                    "default": AUDIO_MODE.default,
                    "choices": list(AUDIO_MODES),
                },
            },
            "max_upload_bytes": MAX_AUDIO_BYTES,
        },
        "map": {
            "method": "POST",
            "path": "/map",
            "body": "json",
            "fields": _field_specs(MapRequest),
            "actions": MAP_ACTION_SCHEMAS,
        },
        "archive": {
            "method": "POST",
            "path": "/archive",
            "body": "json",
            "fields": _field_specs(UrlRequest),
            "ssrf": SSRF_SUMMARY,
            "qualification": WAYBACK_QUALIFICATION,
        },
        "similar": {
            "method": "POST",
            "path": "/similar",
            "body": "json",
            "fields": _field_specs(SimilarRequest),
            "method_note": SIMILAR_METHOD,
        },
    }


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
    engines = _live_engine_options()
    return {
        **capabilities_payload(),
        "options": _options_payload(engines),
        "schema": _schema_payload(engines),
    }


@app.get("/engines")
def engines():
    """Live SearXNG engine/category catalogue; degrades gracefully when offline."""
    data = _live_engine_options()
    return {
        "state": "live" if data["discovery"] == "live" else "degraded",
        **data,
    }


@app.post("/search")
def search(request: SearchRequest):
    if request.pages < 1 or request.limit < 0:
        raise HTTPException(
            status_code=400, detail="pages must be positive and limit nonnegative"
        )
    if request.time_range and request.time_range not in SEARCH_TIME_RANGES:
        raise HTTPException(status_code=400, detail="time_range is not supported")
    try:
        return asyncio.run(
            search_web(
                request.query,
                pages=request.pages,
                limit=request.limit,
                language=request.lang or "all",
                engines=request.engines,
                categories=request.categories,
                params={"time_range": request.time_range}
                if request.time_range
                else None,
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
