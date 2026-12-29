"""Consistent output envelopes and escaped offline HTML/PDF reports."""

import csv
import html
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from rich.console import Console
from rich.json import JSON
from rich.table import Table
from rich.text import Text

from .http import WebError, save_bytes
from .user_config import results_dir


def csv_cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def terminal_text(value):
    return Text(
        "".join(
            c
            for c in str(value)
            if c in "\n\t" or (ord(c) >= 32 and not 127 <= ord(c) <= 159)
        )
    )


def render(record):
    console = Console()
    data = record["data"]
    console.print(
        terminal_text(
            f"web {record['action']}: {record['status']} | {record['timestamp']}"
        )
    )
    if data.get("cache"):
        if data["cache"].get("disk_persistence") is False:
            console.print(
                "Retrieval: live, no persistent result cache. Replay a chosen /tmp result with web show to avoid another provider request."
            )
        else:
            console.print(
                terminal_text(
                    f"Historical snapshot: {data['cache']['state']}; age {data['cache']['age_seconds']}s; original live request: {data['cache']['live_request']}"
                )
            )
    rows = data.get("results", data.get("pages", data.get("engines")))
    if record["action"] == "image":
        console.print(JSON.from_data(data.get("metadata", {})))
        console.print(
            terminal_text(
                f"Sanitized pixels uploaded: {data.get('uploaded_sanitized_pixels')}; OCR query disclosed: {data.get('ocr_query_disclosed')}"
            )
        )
        if not data.get("uploaded_sanitized_pixels"):
            console.print(
                "Local inspection only: no reverse search was requested. Use --online explicitly to upload sanitized pixels."
            )
            return
    if isinstance(rows, list):
        table = Table()
        catalog = record["action"] == "engines"
        for heading in (
            ("Engine", "Categories", "Default enabled")
            if catalog
            else ("#", "Title / state", "URL", "Sources")
        ):
            table.add_column(
                heading,
                overflow="fold",
                no_wrap=False,
                ratio=3 if heading == "URL" else 2 if heading == "Title / state" else 1,
            )
        for index, row in enumerate(rows, 1):
            if catalog:
                enabled = row.get(
                    "enabled", not row["disabled"] if "disabled" in row else "unknown"
                )
                cells = (
                    row.get("name", ""),
                    ", ".join(row.get("categories", [])),
                    enabled,
                )
            else:
                cells = (
                    index,
                    str(row.get("title", row.get("access_state", "")))[:160],
                    row.get("url", ""),
                    ", ".join(
                        row.get("sources")
                        or row.get("engines")
                        or [row.get("engine", row.get("network", ""))]
                    ),
                )
            table.add_row(*(terminal_text(cell) for cell in cells))
        console.print(table)
        console.print(
            terminal_text(
                f"Collected {len(rows)}/{data.get('limit', 'all')} requested; unique candidates={data.get('unique_candidates', len(rows))}; page requests={len(data.get('page_requests', data.get('attempted_pages', [])))}/{data.get('page_budget', 'n/a')}; stop={data.get('stop_reason', 'n/a')}. Coverage is not exhaustive."
            )
        )
        if data.get("engine_coverage"):
            coverage = Table(
                title="Engine coverage in this snapshot (no-results is not a health probe)"
            )
            for heading in ("Engine", "Contributed URLs", "State", "Issues"):
                coverage.add_column(heading, overflow="fold")
            for item in data["engine_coverage"]:
                coverage.add_row(
                    *(
                        terminal_text(v)
                        for v in (
                            item["engine"],
                            item["contributed_urls"],
                            item["state"],
                            "; ".join(item["issues"]),
                        )
                    )
                )
            console.print(coverage)
            console.print(
                "Contribution counts are unique backend candidates before local filters/output limit; default selection is inferred from the catalogue."
            )
        for name in ("upstream_issues", "backend_failures", "errors"):
            if data.get(name):
                console.print(
                    terminal_text(
                        f"{name}: {json.dumps(data[name], ensure_ascii=False)}"
                    )
                )
    elif "text" in data:
        for name in (
            "url",
            "path",
            "title",
            "access_state",
            "mime",
            "characters",
            "sha256",
            "metadata",
            "entities",
            "comparisons",
        ):
            if name in data:
                console.print(terminal_text(f"{name}: {data[name]}"))
        console.print(
            terminal_text(
                data.get("selected_text", data.get("matches", data["text"][:2000]))
            )
        )
        if "queries_disclosed" in data:
            console.print(
                terminal_text(
                    f"Online quotes disclosed: {data['queries_disclosed']}; discovery candidates: {len(data.get('candidates', []))}; checked candidates: {len(data.get('verified_candidates', []))}; lexical/byte overlap candidates: {len(data.get('matching_candidates', []))}. This is not a plagiarism verdict."
                )
            )
            partial_searches = sum(
                bool(item.get("partial")) for item in data.get("searches", [])
            )
            if partial_searches:
                console.print(
                    terminal_text(
                        f"Partial discovery searches: {partial_searches}. Inspect -f json for provider/snapshot details."
                    )
                )
        if data.get("errors"):
            console.print(JSON.from_data({"errors": data["errors"]}))
    elif record["action"] == "audio":
        track = data.get("result", {}).get("track", {})
        console.print(
            terminal_text(
                f"Matched: {data['matched']} | {track.get('title', '')} | {track.get('subtitle', '')}"
            )
        )
        console.print(terminal_text(data["capability"]))
    else:
        console.print(JSON.from_data(data))
    console.print("Terminal preview; use -f json for complete structured data.")


def emit(action, data, *, fmt="table", save_dir=None, no_save=False, report=None):
    record = {
        "action": action,
        "timestamp": datetime.now(UTC).isoformat(),
        "status": "partial" if data.get("partial") else "ok",
        "data": data,
    }
    text = json.dumps(record, ensure_ascii=False, indent=2)
    if not no_save:
        directory = Path(save_dir) if save_dir else results_dir()
        cache_root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        if directory.resolve().is_relative_to(cache_root.resolve()):
            raise WebError(
                "Result JSON is forbidden under XDG_CACHE_HOME; use /var/tmp/kpihx-agents-scratch/web-results, another explicit evidence directory, or --no-save"
            )
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = (
            directory
            / f"{action}_{datetime.now(UTC):%Y%m%d_%H%M%S_%f}_{uuid4().hex[:8]}.json"
        )
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        Console(stderr=True).print(f"Saved: {path}", markup=False)
    if report:
        path = Path(report)
        if path.exists():
            raise WebError("Report already exists; choose another path (no overwrite)")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".html":
            document = (
                '<!doctype html><html lang="en"><meta charset="utf-8">'
                "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'\">"
                "<title>web evidence report</title><style>body{max-width:1000px;margin:3em auto;font:16px sans-serif;background:#111827;color:#eee}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>"
                f"<h1>web evidence report</h1><pre>{html.escape(text)}</pre></html>"
            )
            save_bytes(path, document.encode())
        elif path.suffix.lower() == ".pdf":
            from fpdf import FPDF
            from fpdf.enums import WrapMode

            font = subprocess.run(
                ["fc-match", "-f", "%{file}", "DejaVu Sans"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            if not Path(font).is_file():
                raise WebError(
                    "PDF requires a Unicode font; install fonts-dejavu-core or use HTML"
                )
            pdf = FPDF()
            pdf.add_font("Evidence", fname=font)
            pdf.add_page()
            pdf.set_font("Evidence", size=8)
            for line in text.splitlines():
                pdf.multi_cell(
                    0, 4, line, new_x="LMARGIN", new_y="NEXT", wrapmode=WrapMode.CHAR
                )
            save_bytes(path, pdf.output())
        else:
            raise WebError(
                "Reports support .html or .pdf, not an HTML file disguised as PDF"
            )
        path.chmod(0o600)
        Console(stderr=True).print(f"Report: {path}", markup=False)
    if fmt == "json":
        print(text)
    elif fmt == "md":
        print(f"# web {action}\n\n```json\n{text}\n```")
    elif fmt == "table":
        render(record)
    elif fmt == "jsonl":
        print(json.dumps(record, ensure_ascii=False))
    elif fmt == "csv":
        rows = data.get("results", data.get("pages", [data]))
        if rows:
            keys = list(dict.fromkeys(key for row in rows for key in row))
            writer = csv.DictWriter(sys.stdout, fieldnames=keys)
            writer.writeheader()
            writer.writerows(
                {key: csv_cell(value) for key, value in row.items()} for row in rows
            )
    else:
        raise WebError("Format must be table, json, jsonl, csv or md")
    return 3 if record["status"] == "partial" else 0
