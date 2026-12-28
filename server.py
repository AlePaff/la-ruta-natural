import hashlib
import mimetypes
import os
import posixpath
import re
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

SITE_ROOT = os.path.abspath(os.environ.get("SITE_ROOT", "/site"))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8080"))

REWRITE_HOST_RE = re.compile(
    rb'https?://(?:(?:www\.)?larutanatural\.gob\.ar|phpstack-685737-2489077\.cloudwaysapps\.com)(?::\d+)?',
    re.IGNORECASE,
)
WAYBACK_PREFIX_RE = re.compile(
    rb'https?://web\.archive\.org/web/\d+[a-z_]*/https?://(?:(?:www\.)?larutanatural\.gob\.ar|phpstack-685737-2489077\.cloudwaysapps\.com)(?::\d+)?',
    re.IGNORECASE,
)
SPLIDE_CDN_RE = re.compile(
    rb'https?://cdn\.jsdelivr\.net/npm/@splidejs/splide@3\.6\.12/dist/css/splide\.min\.css',
    re.IGNORECASE,
)
POLYFILL_CDN_RE = re.compile(
    rb'https?://polyfill\.io/v3/polyfill\.min\.js(?:\?[^"\'\s>]*)?',
    re.IGNORECASE,
)

# Pre-index upload filenames for instant fallback across generated/originals folders
UPLOAD_INDEX = {}


def build_upload_index():
    uploads_dir = os.path.join(SITE_ROOT, "panel", "public", "uploads", "rutas-naturales")
    if not os.path.isdir(uploads_dir):
        return
    for dp, _, fns in os.walk(uploads_dir):
        norm_dp = dp.replace("\\", "/")
        is_orig = "/originals" in norm_dp
        for fn in fns:
            key = fn.lower()
            full = os.path.join(dp, fn)
            UPLOAD_INDEX.setdefault(key, []).append((0 if is_orig else 1, -os.path.getsize(full), full))
    for key in UPLOAD_INDEX:
        UPLOAD_INDEX[key].sort()
    print(f"Indexed {len(UPLOAD_INDEX)} unique upload filenames for fallback.", flush=True)

EXTRA_MIMES = {
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".ico": "image/x-icon",
    ".json": "application/json",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".xml": "application/xml",
    ".pdf": "application/pdf",
}


def detect_mime(filepath: str) -> str:
    """Detect MIME type from extension, or sniff magic bytes for extensionless/index.html assets."""
    lower = filepath.lower()
    norm = lower.replace("\\", "/")

    is_directus_asset = "/panel/public/rutas-naturales/assets/" in norm or "/panel/public/uploads/" in norm
    _, ext = os.path.splitext(lower)

    if not is_directus_asset and ext in EXTRA_MIMES:
        return EXTRA_MIMES[ext]

    try:
        with open(filepath, "rb") as f:
            head = f.read(512)
    except OSError:
        return "application/octet-stream"

    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"wOF2"):
        return "font/woff2"
    if head.startswith(b"wOFF"):
        return "font/woff"
    if head.startswith(b"\x00\x01\x00\x00") or head.startswith(b"OTTO"):
        return "font/ttf"
    if head.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"

    stripped = head.lstrip()
    if stripped.startswith(b"<svg") or (stripped.startswith(b"<?xml") and b"<svg" in head.lower()):
        return "image/svg+xml"

    if ext in EXTRA_MIMES:
        return EXTRA_MIMES[ext]

    guessed, _ = mimetypes.guess_type(filepath)
    if guessed:
        return guessed

    if stripped.startswith(b"<!DOCTYPE html") or stripped.startswith(b"<!doctype html") or stripped.startswith(b"<html"):
        return "text/html; charset=utf-8"

    return "application/octet-stream"


def with_query_hash(rel_path: str, query: str) -> str:
    q_digest = hashlib.sha256(query.encode("utf-8")).hexdigest()[:12]
    if "." in posixpath.basename(rel_path):
        pre, _, post = rel_path.rpartition(".")
        return f"{pre}__q{q_digest}.{post}"
    return f"{rel_path}__q{q_digest}"


def safe_join(root: str, rel: str):
    rel = rel.lstrip("/")
    if not rel:
        return root
    # Prevent directory traversal
    candidate = os.path.abspath(os.path.join(root, *rel.split("/")))
    if candidate == root or candidate.startswith(root + os.sep):
        return candidate
    return None


def file_candidate(path_fs: str):
    if not path_fs:
        return None
    if os.path.isfile(path_fs):
        return path_fs
    idx = os.path.join(path_fs, "index.html")
    if os.path.isfile(idx):
        return idx
    return None


def find_query_fallback(rel_path: str):
    """If /assets/css/main.css?v=0.3.0 is missing, fall back to plain file or newest __q* sibling."""
    clean_rel = rel_path.lstrip("/")
    parent_rel = posixpath.dirname(clean_rel)
    base = posixpath.basename(clean_rel)
    parent_fs = safe_join(SITE_ROOT, parent_rel)
    if not parent_fs or not os.path.isdir(parent_fs):
        return None

    if "." in base:
        stem, _, ext = base.rpartition(".")
        prefix = f"{stem}__q"
        suffix = f".{ext}"
    else:
        prefix = f"{base}__q"
        suffix = ""

    matches = []
    try:
        for name in os.listdir(parent_fs):
            if name.startswith(prefix) and name.endswith(suffix):
                full = os.path.join(parent_fs, name)
                hit = file_candidate(full)
                if hit:
                    matches.append(hit)
    except OSError:
        return None

    if not matches:
        return None
    # Prefer the largest or most recently modified match
    matches.sort(key=lambda p: (os.path.getmtime(p), os.path.getsize(p)), reverse=True)
    return matches[0]


def resolve_local_file(raw_path: str, query: str):
    decoded_path = unquote(raw_path)
    # Fix original site double-prefix template bug (/assets/img//panel/...)
    if decoded_path.startswith("/assets/img//panel/"):
        decoded_path = decoded_path[len("/assets/img/"):]
    # Collapse duplicate slashes
    decoded_path = re.sub(r"/+", "/", decoded_path)
    rel = decoded_path.lstrip("/")

    # Handle root -> prefer /index.html if present, else /es/index.html
    if rel == "":
        hit = file_candidate(safe_join(SITE_ROOT, ""))
        if hit:
            return hit
        es_hit = file_candidate(safe_join(SITE_ROOT, "es"))
        if es_hit:
            return es_hit

    # 1. Exact query-hashed match (matches wayback_machine_downloader_straw)
    if query:
        for q in (query, unquote(query)):
            hashed_rel = with_query_hash(rel, q)
            hit = file_candidate(safe_join(SITE_ROOT, hashed_rel))
            if hit:
                return hit

    # 2. Exact path match (handles /assets/css/main.css?v=0.3.0 -> /assets/css/main.css)
    hit = file_candidate(safe_join(SITE_ROOT, rel))
    if hit:
        return hit

    # 3. Trailing slash stripped / added
    stripped = rel.rstrip("/")
    if stripped != rel:
        hit = file_candidate(safe_join(SITE_ROOT, stripped))
        if hit:
            return hit

    # 4. Fallback to any __q* sibling (important for versioned CSS/JS & Directus assets)
    fb = find_query_fallback(rel)
    if fb:
        return fb

    # 5. Fallback across generated/originals upload folders by filename/UUID
    if rel.startswith("panel/public/uploads/rutas-naturales/"):
        base = posixpath.basename(rel).lower()
        hits = UPLOAD_INDEX.get(base)
        if hits:
            return hits[0][2]

    return None


def rewrite_text_body(data: bytes, mime: str) -> bytes:
    if not (mime.startswith("text/html") or mime.startswith("text/css") or "javascript" in mime):
        return data
    data = WAYBACK_PREFIX_RE.sub(b"", data)
    data = REWRITE_HOST_RE.sub(b"", data)
    data = SPLIDE_CDN_RE.sub(b"/assets/vendor/splide.min.css", data)
    data = POLYFILL_CDN_RE.sub(b"/assets/vendor/noop.js", data)
    data = data.replace(b"/assets/img//panel/", b"/panel/")
    return data


class WaybackLocalHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        self._serve(head_only=False)

    def do_HEAD(self):
        self._serve(head_only=True)

    def _serve(self, head_only: bool):
        parsed = urlparse(self.path)
        target = resolve_local_file(parsed.path, parsed.query)

        if not target:
            self.send_error(404, f"Not found locally: {parsed.path}")
            return

        mime = detect_mime(target)
        try:
            with open(target, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(500, "Failed to read file")
            return

        body = rewrite_text_body(body, mime)

        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def log_message(self, format, *args):
        # Log only errors or 404s to keep logs clean, unless VERBOSE=1
        if os.environ.get("VERBOSE") == "1" or (len(args) >= 2 and str(args[1]) not in ("200", "304")):
            super().log_message(format, *args)


if __name__ == "__main__":
    build_upload_index()
    print(f"Serving {SITE_ROOT} on http://{HOST}:{PORT}", flush=True)
    server = ThreadingHTTPServer((HOST, PORT), WaybackLocalHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
