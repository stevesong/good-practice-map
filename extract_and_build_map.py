#!/usr/bin/env python3
"""
Extract data from OFDS good practice spreadsheet and build map assets for
MapLibre GL JS (data.json, countries.geojson, index.html shell).

Thumbnails (popup icons): Each Network Map URL maps to thumbnails/{hash}.png.
Run with --data-only to refresh data.json and countries.geojson from the sheet.
Run with --shell to copy map_shell.html to index.html.
Run with --capture-thumbnails to snapshot pages (Playwright + Chromium) and
resize to map-icon size; direct .pdf URLs and PDF downloads are rasterized with
PyMuPDF (first page). Use --force-capture to refresh existing files.
Run --list-thumbnails to see expected hashes. Manual images still work (.png/.jpg/.webp).
A "Thumbnail URL" column overrides favicon for external images only when set;
local snapshots fill thumbnail_url when the file exists.
"""

import argparse
import hashlib
import importlib.util
import json
import ssl
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

# Paths
SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_HTML = SCRIPT_DIR / "index.html"
OUTPUT_SHELL = SCRIPT_DIR / "map_shell.html"
OUTPUT_DATA_JSON = SCRIPT_DIR / "data.json"
OUTPUT_GEOJSON = SCRIPT_DIR / "countries.geojson"
THUMBNAILS_DIR = SCRIPT_DIR / "thumbnails"

# Viewport capture then resize to square PNG (CSS .popup-thumb is 48px; 2x for sharpness)
THUMB_VIEWPORT = (1280, 720)
THUMB_ICON_PX = 96
THUMB_CAPTURE_TIMEOUT_MS = 60_000
# ArcGIS / Mapbox embeds often need several seconds after domcontentloaded before tiles paint.
THUMB_SETTLE_SEC = 5.5
THUMB_EMBED_MAP_EXTRA_SEC = 3.0
# Large PDFs (e.g. 25MB+ network maps); HTTP read + browser download can be slow.
PDF_HTTP_TIMEOUT_SEC = 300
# PDFs (e.g. state .gov maps) can be multi‑MB; allow a longer browser download wait.
PDF_DOWNLOAD_TIMEOUT_MS = 300_000

# Google Sheets URL - spreadsheet must be shared as "Anyone with the link can view"
GOOGLE_SHEETS_URL = (
    "https://docs.google.com/spreadsheets/d/142RenmlPuxA-0FhV8fS4fbajjhJr66oQUReTN4iFquQ"
    "/export?format=csv&gid=718112952"
)
NATURAL_EARTH_URL = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_50m_admin_0_countries.geojson"

# Map spreadsheet country names to Natural Earth NAME property
COUNTRY_NAME_MAP = {
    "United States": "United States of America",
}

# Countries to exclude (no polygon)
EXCLUDED_COUNTRIES = {"Multiple", "Regional"}

# Columns to include in the filter legend (excludes Country, Network name, URL)
FILTER_COLUMNS = [
    ("nodes", "Nodes"),
    ("map_type", "Map type"),
    ("data_format", "Data format"),
    ("ofds", "OFDS"),
    ("owned_vs_leased", "Distinguishes Owned vs Leased"),
]


def thumbnail_path_for_url(url: str) -> str | None:
    """
    Return relative path like 'thumbnails/abc123def456.png' if the file exists.
    Uses first 12 chars of MD5 hash of URL. Checks for .png and .jpg.
    """
    if not url or not url.strip():
        return None
    h = hashlib.md5(url.strip().encode()).hexdigest()[:12]
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        if (THUMBNAILS_DIR / f"{h}{ext}").exists():
            return f"thumbnails/{h}{ext}"
    return None


def _png_bytes_to_square_icon(png_bytes: bytes, size: int) -> bytes:
    """Fit screenshot inside size×size on white background; return PNG bytes."""
    from PIL import Image

    im = Image.open(BytesIO(png_bytes)).convert("RGBA")
    im.thumbnail((size, size), Image.Resampling.LANCZOS)
    square = Image.new("RGBA", (size, size), (255, 255, 255, 255))
    x = (size - im.width) // 2
    y = (size - im.height) // 2
    square.paste(im, (x, y), im)
    out = BytesIO()
    square.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


def _looks_like_pdf(data: bytes) -> bool:
    if len(data) < 4:
        return False
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    return data[:4] == b"%PDF"


def _http_get_bytes(url: str, timeout: int = 90) -> bytes:
    """GET URL body. Retries once with TLS verification disabled if SSL verification fails."""
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.URLError as e:
        err = str(e)
        if "CERTIFICATE_VERIFY_FAILED" in err or "SSLCertVerificationError" in err:
            ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return resp.read()
        raise


def _page_settle_for_capture(page) -> None:
    """Wait for DOM + common embedded map tiles (ArcGIS, Mapbox, Google embeds)."""
    time.sleep(THUMB_SETTLE_SEC)
    try:
        embed = (
            page.locator('iframe[src*="arcgis"]').count()
            + page.locator('iframe[src*="mapbox.com"]').count()
            + page.locator('iframe[src*="google.com/maps"]').count()
        )
        if embed > 0:
            time.sleep(THUMB_EMBED_MAP_EXTRA_SEC)
    except Exception:
        pass


def _pdf_bytes_to_png(pdf_bytes: bytes, render_max: int = 900) -> bytes:
    """Rasterize first PDF page to PNG bytes (longest side ~ render_max px)."""
    import fitz

    if pdf_bytes.startswith(b"\xef\xbb\xbf"):
        pdf_bytes = pdf_bytes[3:]

    tmp_path: str | None = None
    try:
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        except Exception:
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
                tmp.write(pdf_bytes)
                tmp_path = tmp.name
            doc = fitz.open(tmp_path)
        try:
            page = doc.load_page(0)
            w, h = page.rect.width, page.rect.height
            if w < 1 or h < 1:
                raise ValueError("empty PDF page")
            scale = min(render_max / w, render_max / h)
            scale = max(scale, 0.35)
            mat = fitz.Matrix(scale, scale)
            pix = page.get_pixmap(matrix=mat, alpha=False)
            return pix.tobytes("png")
        finally:
            doc.close()
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)


def _save_pdf_bytes_as_icon(pdf_bytes: bytes, dest: Path) -> None:
    if not _looks_like_pdf(pdf_bytes):
        raise ValueError("response is not a PDF")
    png = _pdf_bytes_to_png(pdf_bytes)
    icon_png = _png_bytes_to_square_icon(png, THUMB_ICON_PX)
    dest.write_bytes(icon_png)


def _is_goto_became_download_error(ex: BaseException) -> bool:
    """Chromium/Playwright errors when navigation turns into a file download."""
    msg = str(ex)
    return "Download is starting" in msg or "net::ERR_ABORTED" in msg


def _read_playwright_download(download) -> bytes:
    path = Path(download.path())
    try:
        return path.read_bytes()
    finally:
        try:
            download.delete()
        except Exception:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _pdf_bytes_via_playwright_download(
    context,
    url: str,
    *,
    page=None,
    timeout_ms: int | None = None,
) -> bytes | None:
    """
    Start a navigation that may become a PDF download; return PDF bytes or None.
    If ``page`` is given, reuse it (after a failed normal goto). Otherwise open a
    temporary page and close it when done.
    """
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    timeout_ms = timeout_ms or PDF_DOWNLOAD_TIMEOUT_MS
    own_page = page is None
    if own_page:
        page = context.new_page()
    try:
        with page.expect_download(timeout=timeout_ms) as dl_info:
            try:
                page.goto(url, wait_until="commit", timeout=timeout_ms)
            except Exception as ex:
                if not _is_goto_became_download_error(ex):
                    raise
        data = _read_playwright_download(dl_info.value)
        return data if _looks_like_pdf(data) else None
    except (TimeoutError, PlaywrightTimeoutError):
        return None
    except Exception:
        return None
    finally:
        if own_page:
            page.close()


def _fetch_pdf_via_playwright_request(context, url: str) -> bytes | None:
    """Use Playwright's HTTP client (browser TLS stack); helps on some WAF / bot filters."""
    try:
        resp = context.request.get(url, timeout=PDF_HTTP_TIMEOUT_SEC * 1000)
        if not resp.ok:
            return None
        body = resp.body()
        return body if _looks_like_pdf(body) else None
    except Exception:
        return None


def _fetch_pdf_bytes_for_thumbnail(context, url: str) -> bytes:
    """
    Prefer HTTP (fast). If the body is not a PDF (HTML error pages, WAF, etc.),
    or HTTP fails, try Playwright fetch then a navigation download.
    """
    pdf_bytes: bytes | None = None
    try:
        raw = _http_get_bytes(url, timeout=PDF_HTTP_TIMEOUT_SEC)
        if _looks_like_pdf(raw):
            pdf_bytes = raw
    except Exception:
        pass
    if pdf_bytes is None:
        pdf_bytes = _fetch_pdf_via_playwright_request(context, url)
    if pdf_bytes is None:
        pdf_bytes = _pdf_bytes_via_playwright_download(context, url)
    if pdf_bytes is None:
        raise RuntimeError("could not fetch a PDF (HTTP did not return PDF and browser download failed)")
    return pdf_bytes


def capture_thumbnails(
    df: pd.DataFrame,
    *,
    force: bool = False,
) -> tuple[int, int]:
    """
    For each unique Network Map URL, save thumbnails/{md5}.png from a headless snapshot
    or from the first page of a PDF (HTTP fetch or Playwright download).
    Skips when the file already exists unless force=True.
    Returns (success_count, fail_count).
    """
    if importlib.util.find_spec("playwright") is None:
        raise SystemExit(
            "Thumbnail capture needs playwright, pillow, and pymupdf. Install with:\n"
            "  pip install -r requirements.txt\n"
            "  playwright install chromium"
        )
    if importlib.util.find_spec("PIL") is None:
        raise SystemExit("Thumbnail capture needs pillow. Run: pip install pillow")
    if importlib.util.find_spec("fitz") is None:
        raise SystemExit("Thumbnail capture needs pymupdf for PDF icons. Run: pip install pymupdf")

    from playwright.sync_api import sync_playwright

    THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
    jobs: list[tuple[str, Path, str]] = []
    seen: set[str] = set()
    for _, row in df.iterrows():
        url = str(row.get("Network Map URL", "")).strip() if pd.notna(row.get("Network Map URL")) else ""
        if not url or url in seen:
            continue
        seen.add(url)
        h = hashlib.md5(url.encode()).hexdigest()[:12]
        dest = THUMBNAILS_DIR / f"{h}.png"
        if dest.exists() and not force:
            continue
        op = str(row.get("Network / Operator Name", "")).strip() or url[:48]
        jobs.append((url, dest, op))

    if not jobs:
        print("No thumbnails to capture (all present, or no map URLs). Use --force-capture to refresh.")
        return (0, 0)

    vw, vh = THUMB_VIEWPORT
    ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
    ok = 0
    fail = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context = browser.new_context(
                viewport={"width": vw, "height": vh},
                user_agent=ua,
                locale="en-US",
                extra_http_headers={
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            for url, dest, op in jobs:
                path_lower = urlparse(url).path.lower()
                if path_lower.endswith(".pdf"):
                    print(f"  PDF: {op}", flush=True)
                    try:
                        pdf_bytes = _fetch_pdf_bytes_for_thumbnail(context, url)
                        _save_pdf_bytes_as_icon(pdf_bytes, dest)
                        ok += 1
                    except Exception as ex:
                        print(f"    Failed: {ex}", flush=True)
                        fail += 1
                    continue

                page = context.new_page()
                try:
                    print(f"  Capturing: {op}", flush=True)
                    png: bytes | None = None
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=THUMB_CAPTURE_TIMEOUT_MS)
                        _page_settle_for_capture(page)
                        png = page.screenshot(full_page=False, type="png")
                    except Exception as ex:
                        if not _is_goto_became_download_error(ex):
                            print(f"    Failed: {ex}", flush=True)
                            fail += 1
                            continue
                        # Reuse this page: first goto already turned into a download; a fresh page
                        # can miss session state. expect_download + second goto matches Playwright’s pattern.
                        pdf_bytes = _pdf_bytes_via_playwright_download(context, url, page=page)
                        if pdf_bytes is None:
                            print(
                                f"    Failed: navigation triggered a download but no PDF was received ({ex})",
                                flush=True,
                            )
                            fail += 1
                            continue
                        png = _pdf_bytes_to_png(pdf_bytes)
                    icon_png = _png_bytes_to_square_icon(png, THUMB_ICON_PX)
                    dest.write_bytes(icon_png)
                    ok += 1
                finally:
                    page.close()
        finally:
            browser.close()

    return (ok, fail)


def load_spreadsheet() -> pd.DataFrame:
    """Load and clean the spreadsheet from Google Sheets."""
    req = urllib.request.Request(
        GOOGLE_SHEETS_URL,
        headers={"User-Agent": "Mozilla/5.0 (compatible; OFDS-Map/1.0)"},
    )
    with urllib.request.urlopen(req) as response:
        df = pd.read_csv(response, encoding="utf-8")
    df = df[df["Country"].notna()]
    df["Country"] = df["Country"].astype(str).str.strip()
    df = df[~df["Country"].isin(EXCLUDED_COUNTRIES)]
    return df


def group_records_by_country(df: pd.DataFrame) -> dict:
    """
    Group records by Natural Earth country name.
    Returns {ne_country_name: [list of record dicts]}.
    """
    result = {}
    for _, row in df.iterrows():
        spreadsheet_country = row["Country"]
        ne_country = COUNTRY_NAME_MAP.get(spreadsheet_country, spreadsheet_country)

        map_url = str(row.get("Network Map URL", "")).strip() if pd.notna(row.get("Network Map URL")) else ""
        sheet_thumb = str(row.get("Thumbnail URL", "")).strip() if pd.notna(row.get("Thumbnail URL")) else ""
        local_thumb = thumbnail_path_for_url(map_url) if map_url else None
        record = {
            "operator": str(row.get("Network / Operator Name", "")).strip(),
            "url": map_url,
            "thumbnail_url": sheet_thumb or (local_thumb or ""),
            "region": str(row.get("Region", "")).strip() if pd.notna(row.get("Region")) else "",
            "nodes": str(row.get("Nodes", "")).strip() if pd.notna(row.get("Nodes")) else "",
            "node_accuracy": str(row.get("Node Accuracy", "")).strip() if pd.notna(row.get("Node Accuracy")) else "",
            "spans": str(row.get("Spans", "")).strip() if pd.notna(row.get("Spans")) else "",
            "span_accuracy": str(row.get("Span Accuracy", "")).strip() if pd.notna(row.get("Span Accuracy")) else "",
            "map_type": str(row.get("Map type", "")).strip() if pd.notna(row.get("Map type")) else "",
            "data_format": str(row.get("Data format", "")).strip() if pd.notna(row.get("Data format")) else "",
            "ofds": str(row.get("OFDS", "")).strip() if pd.notna(row.get("OFDS")) else "",
            "owned_vs_leased": str(row.get("Distinguishes Owned vs Leased", "")).strip()
            if pd.notna(row.get("Distinguishes Owned vs Leased"))
            else "",
        }

        if ne_country not in result:
            result[ne_country] = []
        result[ne_country].append(record)

    return result


def fetch_and_filter_geojson(countries_needed: set) -> dict:
    """
    Fetch Natural Earth GeoJSON and filter to countries present in the spreadsheet.
    Adds id to each feature for MapLibre feature-state.
    """
    with urllib.request.urlopen(NATURAL_EARTH_URL) as r:
        data = json.load(r)

    filtered_features = []
    for i, f in enumerate(data["features"]):
        name = f["properties"].get("NAME")
        if name in countries_needed:
            f = dict(f)
            f["id"] = i
            filtered_features.append(f)

    return {"type": "FeatureCollection", "features": filtered_features}


def build_filter_options(records_by_country: dict) -> list:
    """
    Build filter options from records: list of (key, label, values).
    Only include columns with at least 2 distinct values.
    """
    value_sets = {key: set() for key, _ in FILTER_COLUMNS}
    for records in records_by_country.values():
        for r in records:
            for key, _ in FILTER_COLUMNS:
                v = r.get(key, "")
                if v:
                    value_sets[key].add(v)

    result = []
    for key, label in FILTER_COLUMNS:
        vals = sorted(value_sets[key])
        if vals:
            result.append({"key": key, "label": label, "values": vals})
    return result


def build_map_data(records_by_country: dict, filter_options: list) -> dict:
    """Build the data.json payload served to the map shell."""
    return {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "records_by_country": records_by_country,
        "filter_options": filter_options,
    }


def write_data_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_countries_geojson(path: Path, geojson: dict) -> None:
    path.write_text(json.dumps(geojson), encoding="utf-8")


def write_shell_html(path: Path) -> None:
    """Copy map_shell.html to index.html (or map_shell.html if missing)."""
    source = OUTPUT_SHELL if OUTPUT_SHELL.exists() else path
    if source == path and not path.exists():
        raise SystemExit(f"Shell template not found: {OUTPUT_SHELL}")
    path.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")


def build_legend_html(filter_options: list) -> str:
    """Build the legend HTML with checkboxes for each filter option."""
    parts = ['<div class="legend"><h3>Map Features</h3>']
    for opt in filter_options:
        parts.append(f'<div class="filter-group"><div class="filter-label">{opt["label"]}</div>')
        for val in opt["values"]:
            safe_id = f"filter_{opt['key']}_{val}".replace(" ", "_").replace("?", "_")
            json_val = json.dumps(val).replace("'", "&#39;")
            parts.append(
                f'<label class="filter-check"><input type="checkbox" '
                f"data-key=\"{opt['key']}\" data-value='{json_val}' id=\"{safe_id}\"> {val}</label>"
            )
        parts.append("</div>")
    parts.append("</div>")
    return "\n".join(parts)


def generate_html(records_by_country: dict, geojson: dict, filter_options: list) -> str:
    """Generate the full HTML document with embedded data and MapLibre map."""
    records_json = json.dumps(records_by_country)
    geojson_json = json.dumps(geojson)
    filter_options_json = json.dumps(filter_options)
    legend_html = build_legend_html(filter_options)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <title>OFDS Good Practice Map</title>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="stylesheet" href="https://unpkg.com/maplibre-gl@5.20.0/dist/maplibre-gl.css">
    <script src="https://unpkg.com/maplibre-gl@5.20.0/dist/maplibre-gl.js"></script>
    <style>
        body {{ margin: 0; padding: 0; }}
        html, body, #map {{ height: 100%; }}

        .map-title {{
            position: absolute;
            bottom: 16px;
            left: 50%;
            transform: translateX(-50%);
            font: 18px/1.4 -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            font-weight: 600;
            color: #333;
            z-index: 1;
            background: rgba(255, 255, 255, 0.97);
            backdrop-filter: blur(8px);
            padding: 10px 24px;
            border-radius: 8px;
            border: 1px solid rgba(0, 0, 0, 0.08);
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.08);
        }}

        .legend {{
            position: absolute;
            top: 16px;
            left: 16px;
            background: rgba(255, 255, 255, 0.97);
            backdrop-filter: blur(8px);
            padding: 20px 20px 16px;
            border-radius: 8px;
            border: 1px solid rgba(0, 0, 0, 0.08);
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.08);
            max-height: 82vh;
            overflow-y: auto;
            font: 13px/1.5 -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            color: #333;
            z-index: 1;
        }}
        .legend h3 {{
            margin: 0 0 16px 0;
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.05em;
            text-transform: uppercase;
            color: #666;
        }}
        .filter-group {{ margin-bottom: 14px; }}
        .filter-group:last-child {{ margin-bottom: 0; }}
        .filter-label {{
            font-size: 11px;
            font-weight: 600;
            letter-spacing: 0.03em;
            color: #555;
            margin-bottom: 6px;
        }}
        .filter-check {{
            display: block;
            margin: 3px 0;
            cursor: pointer;
            font-size: 13px;
            color: #444;
        }}
        .filter-check:hover {{ color: #111; }}
        .filter-check input {{
            margin-right: 8px;
            accent-color: #4a6fa5;
        }}

        .maplibregl-popup {{
            max-width: 360px;
            font: 14px/1.5 -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
        }}
        .maplibregl-popup-content {{
            padding: 16px 18px;
            border-radius: 8px;
            border: 1px solid rgba(0, 0, 0, 0.08);
            box-shadow: 0 4px 24px rgba(0, 0, 0, 0.12);
        }}
        .maplibregl-popup-content strong:first-child {{
            display: block;
            font-size: 13px;
            font-weight: 600;
            color: #333;
            margin-bottom: 12px;
            padding-bottom: 10px;
            border-bottom: 1px solid rgba(0, 0, 0, 0.06);
        }}
        .maplibregl-popup a {{
            color: #3d6cb9;
            text-decoration: none;
        }}
        .maplibregl-popup a:hover {{
            color: #2a4d8a;
            text-decoration: underline;
        }}
        .popup-record {{
            display: flex;
            align-items: center;
            gap: 12px;
            margin: 10px 0;
            padding: 6px 0;
        }}
        .popup-record:first-of-type {{ margin-top: 0; padding-top: 0; }}
        .popup-record:last-of-type {{ margin-bottom: 0; padding-bottom: 0; }}
        .popup-thumb {{
            width: 48px;
            height: 48px;
            object-fit: contain;
            border-radius: 6px;
            flex-shrink: 0;
            border: 1px solid rgba(0, 0, 0, 0.06);
        }}
    </style>
</head>
<body>
<div id="map"></div>
<div class="map-title">Operator Maps of Fibre Networks</div>
{legend_html}
<script>
    const RECORDS_BY_COUNTRY = {records_json};
    const COUNTRY_GEOJSON = {geojson_json};
    const FILTER_OPTIONS = {filter_options_json};

    function getActiveFilters() {{
        const filters = {{}};
        document.querySelectorAll('.legend input[type="checkbox"]:checked').forEach(cb => {{
            const key = cb.dataset.key;
            const val = JSON.parse(cb.dataset.value);
            if (!filters[key]) filters[key] = new Set();
            filters[key].add(val);
        }});
        return filters;
    }}

    function recordMatchesFilters(record, filters) {{
        const keys = Object.keys(filters);
        if (keys.length === 0) return true;
        for (const key of keys) {{
            const allowed = filters[key];
            const val = record[key] || '';
            if (!allowed.has(val)) return false;
        }}
        return true;
    }}

    function getFilteredRecords(countryName) {{
        const records = RECORDS_BY_COUNTRY[countryName] || [];
        const filters = getActiveFilters();
        if (Object.keys(filters).length === 0) return records;
        return records.filter(r => recordMatchesFilters(r, filters));
    }}

    const map = new maplibregl.Map({{
        container: 'map',
        style: 'https://tiles.openfreemap.org/styles/bright',
        center: [20, 20],
        zoom: 2
    }});

    const popup = new maplibregl.Popup({{
        closeButton: false,
        closeOnClick: false
    }});

    let hoveredFeatureId = null;
    let lastPopupCountry = null;
    let popupRemoveTimeout = null;
    let popupPinned = false;

    function getFilteredGeoJSON() {{
        const filters = getActiveFilters();
        if (Object.keys(filters).length === 0) return COUNTRY_GEOJSON;
        const matchingCountries = new Set();
        for (const countryName of Object.keys(RECORDS_BY_COUNTRY)) {{
            if (getFilteredRecords(countryName).length > 0) {{
                matchingCountries.add(countryName);
            }}
        }}
        return {{
            type: 'FeatureCollection',
            features: COUNTRY_GEOJSON.features.filter(f => matchingCountries.has(f.properties.NAME))
        }};
    }}

    const GLOBE_SVG = 'data:image/svg+xml,' + encodeURIComponent(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="#666" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">'
        + '<circle cx="12" cy="12" r="10"/>'
        + '<path d="M2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>'
        + '</svg>'
    );

    function getPopupThumbSrc(r) {{
        if (r.thumbnail_url) return r.thumbnail_url;
        if (!r.url) return '';
        try {{
            const u = new URL(r.url);
            return u.protocol + '//' + u.hostname + '/favicon.ico';
        }} catch (e) {{ return ''; }}
    }}

    function updatePopup(countryName, lngLat) {{
        const records = getFilteredRecords(countryName);
        let html = '<strong>' + countryName + '</strong><br>';
        records.forEach(r => {{
            const thumbSrc = getPopupThumbSrc(r);
            const op = r.url
                ? '<a href="' + r.url + '" target="_blank" rel="noopener">' + r.operator + '</a>'
                : r.operator;
            if (r.url) {{
                const imgTag = thumbSrc
                    ? '<img class="popup-thumb" src="' + thumbSrc + '" alt="" onerror="this.onerror=null;this.src=GLOBE_SVG">'
                    : '<img class="popup-thumb" src="' + GLOBE_SVG + '" alt="">';
                html += '<div class="popup-record"><a href="' + r.url + '" target="_blank" rel="noopener">'
                    + imgTag + '</a><span>' + op + '</span></div>';
            }} else {{
                html += '<div class="popup-record"><span>' + op + '</span></div>';
            }}
        }});
        popup.setLngLat(lngLat).setHTML(html).addTo(map);
    }}

    function applyFilterStyles() {{
        if (!map.getSource('countries')) return;
        const newData = getFilteredGeoJSON();
        map.getSource('countries').setData(newData);
        if (hoveredFeatureId !== null) {{
            try {{
                map.setFeatureState({{ source: 'countries', id: hoveredFeatureId }}, {{ hover: false }});
            }} catch (e) {{}}
        }}
        hoveredFeatureId = null;
        if (lastPopupCountry) {{
            const records = getFilteredRecords(lastPopupCountry);
            if (records.length > 0) {{
                const coords = popup.getLngLat();
                if (coords) updatePopup(lastPopupCountry, coords);
            }} else {{
                popup.remove();
                lastPopupCountry = null;
            }}
        }}
    }}

    document.querySelectorAll('.legend input[type="checkbox"]').forEach(cb => {{
        cb.addEventListener('change', () => {{
            applyFilterStyles();
        }});
    }});

    map.on('load', () => {{
        map.addSource('countries', {{
            type: 'geojson',
            data: COUNTRY_GEOJSON
        }});

        map.addLayer({{
            id: 'countries-fill',
            type: 'fill',
            source: 'countries',
            layout: {{}},
            paint: {{
                'fill-color': '#627BC1',
                'fill-opacity': [
                    'case',
                    ['boolean', ['feature-state', 'hover'], false],
                    0.8,
                    0.3
                ]
            }}
        }});

        map.addLayer({{
            id: 'countries-outline',
            type: 'line',
            source: 'countries',
            layout: {{}},
            paint: {{
                'line-color': '#627BC1',
                'line-width': 1
            }}
        }});

        map.on('mousemove', 'countries-fill', (e) => {{
            if (popupPinned) return;
            if (e.features.length > 0) {{
                const feature = e.features[0];
                const countryName = feature.properties.NAME;

                if (hoveredFeatureId !== null) {{
                    map.setFeatureState(
                        {{ source: 'countries', id: hoveredFeatureId }},
                        {{ hover: false }}
                    );
                }}
                hoveredFeatureId = feature.id;
                map.setFeatureState(
                    {{ source: 'countries', id: hoveredFeatureId }},
                    {{ hover: true }}
                );

                map.getCanvas().style.cursor = 'pointer';
                lastPopupCountry = countryName;
                updatePopup(countryName, e.lngLat);
            }}
        }});

        function removePopupAndReset() {{
            popupPinned = false;
            if (hoveredFeatureId !== null) {{
                try {{
                    map.setFeatureState(
                        {{ source: 'countries', id: hoveredFeatureId }},
                        {{ hover: false }}
                    );
                }} catch (e) {{}}
            }}
            hoveredFeatureId = null;
            lastPopupCountry = null;
            map.getCanvas().style.cursor = '';
            popup.remove();
        }}

        let justClickedCountry = false;
        map.on('click', 'countries-fill', (e) => {{
            if (e.features.length > 0) {{
                justClickedCountry = true;
                setTimeout(() => {{ justClickedCountry = false; }}, 50);
                popupPinned = true;
                const countryName = e.features[0].properties.NAME;
                updatePopup(countryName, e.lngLat);
            }}
        }});

        map.on('click', () => {{
            if (justClickedCountry) return;
            if (popupPinned) removePopupAndReset();
        }});

        map.on('mouseleave', 'countries-fill', () => {{
            if (popupPinned) return;
            clearTimeout(popupRemoveTimeout);
            popupRemoveTimeout = setTimeout(removePopupAndReset, 250);
        }});

        map.getContainer().addEventListener('mouseover', (e) => {{
            if (e.target.closest('.maplibregl-popup')) {{
                clearTimeout(popupRemoveTimeout);
                popupRemoveTimeout = null;
            }}
        }});
        map.getContainer().addEventListener('mouseout', (e) => {{
            if (e.target.closest('.maplibregl-popup') && !e.relatedTarget?.closest('.maplibregl-popup')) {{
                removePopupAndReset();
            }}
        }});
    }});
</script>
</body>
</html>
"""


def list_thumbnail_names(df: pd.DataFrame) -> None:
    """Print expected thumbnail filenames for each unique map URL."""
    THUMBNAILS_DIR.mkdir(exist_ok=True)
    seen = set()
    for _, row in df.iterrows():
        url = str(row.get("Network Map URL", "")).strip() if pd.notna(row.get("Network Map URL")) else ""
        if not url or url in seen:
            continue
        seen.add(url)
        h = hashlib.md5(url.encode()).hexdigest()[:12]
        op = str(row.get("Network / Operator Name", "")).strip()
        exists = any((THUMBNAILS_DIR / f"{h}{e}").exists() for e in (".png", ".jpg", ".jpeg", ".webp"))
        status = " (exists)" if exists else ""
        print(f"  {h}.png  <- {op}")
    print(f"\nAdd images to {THUMBNAILS_DIR}/ with the names above, or run with --capture-thumbnails.")
    print("Supported formats: .png, .jpg, .jpeg, .webp")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build OFDS Good Practice Map")
    parser.add_argument(
        "--data-only",
        action="store_true",
        help="Write data.json and countries.geojson from the spreadsheet",
    )
    parser.add_argument(
        "--shell",
        action="store_true",
        help="Copy map_shell.html to index.html",
    )
    parser.add_argument(
        "--list-thumbnails",
        action="store_true",
        help="Print expected thumbnail filenames for each map URL and exit",
    )
    parser.add_argument(
        "--capture-thumbnails",
        action="store_true",
        help="Snapshot each map URL (headless Chromium), save resized PNGs under thumbnails/",
    )
    parser.add_argument(
        "--force-capture",
        action="store_true",
        help="With --capture-thumbnails, overwrite existing thumbnail PNGs",
    )
    args = parser.parse_args()

    if not any([args.data_only, args.shell, args.capture_thumbnails, args.list_thumbnails]):
        args.data_only = True

    if args.shell:
        write_shell_html(OUTPUT_HTML)
        print(f"Wrote {OUTPUT_HTML}")

    if not (args.data_only or args.capture_thumbnails or args.list_thumbnails):
        return

    df = load_spreadsheet()

    if args.list_thumbnails:
        print("Expected thumbnail filenames (URL hash -> operator):")
        list_thumbnail_names(df)
        return

    if args.capture_thumbnails:
        n_ok, n_bad = capture_thumbnails(df, force=args.force_capture)
        print(f"Capture finished: {n_ok} saved, {n_bad} failed.")
        if not args.data_only:
            return

    records_by_country = group_records_by_country(df)
    countries_needed = set(records_by_country.keys())

    THUMBNAILS_DIR.mkdir(exist_ok=True)
    print(f"Loaded {len(df)} records for {len(countries_needed)} countries")

    if args.data_only:
        geojson = fetch_and_filter_geojson(countries_needed)
        print(f"Filtered GeoJSON to {len(geojson['features'])} country features")

        filter_options = build_filter_options(records_by_country)
        payload = build_map_data(records_by_country, filter_options)
        write_data_json(OUTPUT_DATA_JSON, payload)
        write_countries_geojson(OUTPUT_GEOJSON, geojson)
        print(f"Wrote {OUTPUT_DATA_JSON}")
        print(f"Wrote {OUTPUT_GEOJSON}")


if __name__ == "__main__":
    main()
