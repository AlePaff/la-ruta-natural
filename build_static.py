#!/usr/bin/env python3
"""Convert the Wayback Machine mirror (served dynamically by server.py)
into a pure, GitHub Pages-ready static website.

What it does (all at build time so no Python/Docker server is needed in production):
1. Copies only clean pages/assets (skips Wayback artifacts like .cdx.json, __q* page dupes, %5C, etc.).
2. Bakes in all URL rewrites that server.py did dynamically:
   - Strips Wayback Machine prefixes and original domain hosts (larutanatural.gob.ar, cloudwaysapps.com).
   - Replaces external broken CDNs (splide CSS, polyfill.io) with local vendor files.
   - Fixes the original site's /assets/img//panel/ double-prefix bug.
3. Resolves Directus extensionless assets (/panel/public/rutas-naturales/assets/<id>[?query])
   into real flat files with detected extensions (.jpg, .png, .webp, .gif, .pdf, .svg) so
   GitHub Pages serves the right Content-Type header instead of text/html.
4. Resolves missing upload variants via the same filename fallback index as server.py.
5. Copies ONLY referenced media files from panel/ to drop unused assets.
6. Rewrites internal root-relative links (/es/..., /assets/..., /panel/..., /dist/...)
   to relative paths (../...) so the SAME build works on both:
   - https://<user>.github.io/ (root site)
   - https://<user>.github.io/<repo>/ (project repo URL)
   - Cloudflare Pages / Netlify / custom domains / local static servers
7. Optimizes JPEG/PNG images (preserving dimensions up to --max-dim) so the final site
   fits comfortably under GitHub Pages' 1 GB limit.
8. Writes .nojekyll and a simple 404.html.
"""

import argparse
import hashlib
import os
import posixpath
import re
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from urllib.parse import unquote

try:
    from PIL import Image, ImageOps
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

WAYBACK_PREFIX_RE = re.compile(
    r'https?://web\.archive\.org/web/\d+[a-z_]*/https?://(?:(?:www\.)?larutanatural\.gob\.ar|phpstack-685737-2489077\.cloudwaysapps\.com)(?::\d+)?',
    re.IGNORECASE,
)
REWRITE_HOST_RE = re.compile(
    r'https?://(?:(?:www\.)?larutanatural\.gob\.ar|phpstack-685737-2489077\.cloudwaysapps\.com)(?::\d+)?',
    re.IGNORECASE,
)
SPLIDE_CDN_RE = re.compile(
    r'https?://cdn\.jsdelivr\.net/npm/@splidejs/splide@3\.6\.12/dist/css/splide\.min\.css',
    re.IGNORECASE,
)
POLYFILL_CDN_RE = re.compile(
    r'https?://polyfill\.io/v3/polyfill\.min\.js(?:\?[^"\'\s>]*)?',
    re.IGNORECASE,
)

# Matches /panel/public/rutas-naturales/assets/<id>[?query]
DIRECTUS_REF_RE = re.compile(
    r'/panel/public/rutas-naturales/assets/([A-Za-z0-9_-]+)(?:\?([^"\'\s\)\><#]*))?',
    re.IGNORECASE,
)
# Matches /panel/public/uploads/rutas-naturales/...
UPLOAD_REF_RE = re.compile(
    r'/panel/public/uploads/rutas-naturales/([^"\'\s\)\><\?#]+)(?:\?[^"\'\s\)\><#]*)?',
    re.IGNORECASE,
)
# Matches HTML attributes pointing to root-relative paths (not //protocol-relative)
ATTR_ROOT_RE = re.compile(
    r'(\b(?:href|src|action|data-src|poster)=)(["\'])(/(?!/)(?:[^"\']*))\2',
    re.IGNORECASE,
)
# Matches CSS url(...) pointing to root-relative paths
CSS_URL_ROOT_RE = re.compile(
    r'url\(\s*(["\']?)(/(?!/)(?:[^"\'\)]+))\1\s*\)',
    re.IGNORECASE,
)
# Matches JS var basePath = "/";
BASE_PATH_RE = re.compile(r'(var\s+basePath\s*=\s*)(["\'])/\2', re.IGNORECASE)

QUERY_HASH_RE = re.compile(r'__q[0-9a-f]{12}', re.IGNORECASE)

SKIP_TOP_DIRS = {
    "%5C",
    ".well-known",
    "es)",
    "ext",
    "feed",
    "https%3A",
    "n",
    "panel",
    "permissions",
}


def detect_ext(filepath: str) -> str:
    """Detect real file extension from magic bytes (crucial for extensionless Directus assets)."""
    try:
        with open(filepath, "rb") as f:
            head = f.read(512)
    except OSError:
        return ".bin"

    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return ".gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith(b"%PDF-"):
        return ".pdf"
    if head.startswith(b"wOF2"):
        return ".woff2"
    if head.startswith(b"wOFF"):
        return ".woff"
    if head.startswith(b"\x00\x01\x00\x00") or head.startswith(b"OTTO"):
        return ".ttf"
    if head.startswith(b"\x00\x00\x01\x00"):
        return ".ico"

    stripped = head.lstrip()
    if stripped.startswith(b"<svg") or (stripped.startswith(b"<?xml") and b"<svg" in head.lower()):
        return ".svg"

    orig_ext = os.path.splitext(filepath)[1].lower()
    if orig_ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".pdf"):
        return ".jpg" if orig_ext == ".jpeg" else orig_ext
    return ".jpg"


def query_hash(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8")).hexdigest()[:12]


def rel_prefix_to_root(rel_dir: str) -> str:
    """Return './', '../', '../../', etc. from a posix relative directory to site root."""
    rel_dir = rel_dir.strip("/")
    if not rel_dir:
        return "./"
    depth = len(rel_dir.split("/"))
    return "../" * depth


def to_relative_url(target_abs_path: str, cur_rel_dir: str, is_dir_route: bool = False) -> str:
    """Convert a root-relative path like '/assets/css/main.css?v=0.3.0#top' to relative path."""
    # Separate fragment and query
    fragment = ""
    if "#" in target_abs_path:
        target_abs_path, fragment = target_abs_path.split("#", 1)
        fragment = "#" + fragment
    if "?" in target_abs_path:
        path_only, _query = target_abs_path.split("?", 1)
    else:
        path_only = target_abs_path

    # Normalize duplicate slashes
    path_only = re.sub(r"/+", "/", path_only)
    had_trailing_slash = path_only.endswith("/")
    clean = path_only.lstrip("/")

    if not clean:
        return rel_prefix_to_root(cur_rel_dir) + fragment

    prefix = rel_prefix_to_root(cur_rel_dir)
    rel = prefix + clean
    if (had_trailing_slash or is_dir_route) and not rel.endswith("/"):
        rel += "/"
    return rel + fragment


def build_indexes(src_root: str):
    """Pre-index Directus assets and upload filenames for fast resolution."""
    directus_dir = os.path.join(src_root, "panel", "public", "rutas-naturales", "assets")
    directus_exact = {}   # folder_name.lower() -> file_path
    directus_by_id = {}   # base_id.lower() -> list[(is_plain, -mtime, -size, file_path)]

    if os.path.isdir(directus_dir):
        for name in os.listdir(directus_dir):
            fp = os.path.join(directus_dir, name, "index.html")
            if not os.path.isfile(fp):
                continue
            low = name.lower()
            directus_exact[low] = fp
            base_id = low.split("__q", 1)[0]
            is_plain = 0 if "__q" not in low else 1
            st = os.stat(fp)
            directus_by_id.setdefault(base_id, []).append((is_plain, -st.st_mtime, -st.st_size, fp))
        for k in directus_by_id:
            directus_by_id[k].sort()

    uploads_dir = os.path.join(src_root, "panel", "public", "uploads", "rutas-naturales")
    upload_exact = {}     # rel_posix_lower -> file_path
    upload_by_name = {}   # basename_lower -> list[(is_orig, -size, file_path)]

    if os.path.isdir(uploads_dir):
        for dp, _, fns in os.walk(uploads_dir):
            norm_dp = dp.replace("\\", "/")
            is_orig = 0 if "/originals" in norm_dp else 1
            for fn in fns:
                fp = os.path.join(dp, fn)
                rel = os.path.relpath(fp, uploads_dir).replace("\\", "/").lower()
                upload_exact[rel] = fp
                upload_by_name.setdefault(fn.lower(), []).append((is_orig, -os.path.getsize(fp), fp))
        for k in upload_by_name:
            upload_by_name[k].sort()

    print(
        f"Indexed {len(directus_by_id)} unique Directus asset IDs "
        f"({len(directus_exact)} variants) and {len(upload_exact)} upload files."
    )
    return directus_exact, directus_by_id, upload_exact, upload_by_name


def rewrite_text_common(text: str) -> str:
    text = WAYBACK_PREFIX_RE.sub("", text)
    text = REWRITE_HOST_RE.sub("", text)
    text = SPLIDE_CDN_RE.sub("/assets/vendor/splide.min.css", text)
    text = POLYFILL_CDN_RE.sub("/assets/vendor/noop.js", text)
    text = text.replace("/assets/img//panel/", "/panel/")
    return text


def optimize_and_copy(task):
    """Copy a media file from src to dst, optionally compressing JPEG/PNG with Pillow."""
    src, dst, max_dim, jpeg_quality, optimize_images, min_compress_bytes = task
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    ext = os.path.splitext(dst)[1].lower()
    src_size = os.path.getsize(src)

    if not optimize_images or not HAS_PIL or ext not in (".jpg", ".jpeg", ".png") or src_size < min_compress_bytes:
        shutil.copy2(src, dst)
        return src_size, src_size

    try:
        with Image.open(src) as img:
            if ext in (".jpg", ".jpeg"):
                img = ImageOps.exif_transpose(img)
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                if max_dim and max(img.size) > max_dim:
                    img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = BytesIO()
                img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True, progressive=True)
                data = buf.getvalue()
                if len(data) < src_size:
                    with open(dst, "wb") as out:
                        out.write(data)
                    return src_size, len(data)
            elif ext == ".png":
                if max_dim and max(img.size) > max_dim:
                    img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
                buf = BytesIO()
                img.save(buf, format="PNG", optimize=True)
                data = buf.getvalue()
                if len(data) < src_size:
                    with open(dst, "wb") as out:
                        out.write(data)
                    return src_size, len(data)
    except Exception:
        pass

    shutil.copy2(src, dst)
    return src_size, src_size


def write_404_page(out_root: str):
    html = """<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Página no encontrada | La Ruta Natural</title>
  <style>
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      display: flex; align-items: center; justify-content: center;
      min-height: 100vh; margin: 0; padding: 24px;
      background: #f5f7f6; color: #1b2a24; text-align: center;
    }
    main { max-width: 480px; }
    h1 { font-size: 2rem; margin-bottom: 0.5rem; }
    p { line-height: 1.5; color: #445850; }
    a {
      display: inline-block; margin-top: 1rem; padding: 0.7rem 1.4rem;
      background: #1f6f54; color: #fff; text-decoration: none; border-radius: 6px;
    }
    a:hover { background: #16543f; }
  </style>
</head>
<body>
  <main>
    <h1>404 - Página no encontrada</h1>
    <p>Este enlace no está disponible en el archivo estático de La Ruta Natural.</p>
    <a href="./">Volver al inicio</a>
  </main>
</body>
</html>
"""
    with open(os.path.join(out_root, "404.html"), "w", encoding="utf-8") as f:
        f.write(html)


def main():
    parser = argparse.ArgumentParser(description="Build static GitHub Pages site from Wayback mirror.")
    parser.add_argument("--src", default="websites/larutanatural.gob.ar", help="Source mirror directory")
    parser.add_argument("--out", default="public_site", help="Output static directory")
    parser.add_argument("--langs", default="es,en,pt", help="Comma-separated language dirs to include (default: es,en,pt)")
    parser.add_argument("--max-dim", type=int, default=1600, help="Max image width/height in px (0 to disable resize)")
    parser.add_argument("--jpeg-quality", type=int, default=75, help="JPEG compression quality (default: 75)")
    parser.add_argument("--no-optimize", action="store_true", help="Disable image optimization")
    parser.add_argument("--workers", type=int, default=max(2, (os.cpu_count() or 4)), help="Parallel workers for image processing")
    args = parser.parse_args()

    src_root = os.path.abspath(args.src)
    out_root = os.path.abspath(args.out)
    langs = [x.strip() for x in args.langs.split(",") if x.strip()]
    optimize_images = not args.no_optimize

    if not os.path.isdir(src_root):
        print(f"ERROR: Source directory not found: {src_root}", file=sys.stderr)
        sys.exit(1)

    if optimize_images and not HAS_PIL:
        print("WARNING: Pillow not installed; images will be copied without compression.")
        print("         Run inside Docker or install Pillow to fit under GitHub Pages' 1 GB limit.")

    print(f"Building static site: {src_root} -> {out_root}")
    print(f"Languages: {langs} | Optimize images: {optimize_images} | Max dim: {args.max_dim}px | JPEG q={args.jpeg_quality}")

    if os.path.exists(out_root):
        shutil.rmtree(out_root)
    os.makedirs(out_root, exist_ok=True)

    directus_exact, directus_by_id, upload_exact, upload_by_name = build_indexes(src_root)

    # Track copy/optimize tasks deduplicated by destination relative path
    media_tasks = {}       # dst_rel_posix -> src_abs_path
    directus_map = {}      # (base_id_low, q_raw) -> out_rel_url (starting with /panel/...)
    directus_ext_cache = {}
    missing_directus = set()
    missing_uploads = set()

    def resolve_directus(asset_id: str, q_raw: str) -> str:
        key = (asset_id.lower(), q_raw or "")
        if key in directus_map:
            return directus_map[key]

        base_low = asset_id.lower()
        hit = None
        out_stem = base_low

        if q_raw:
            for q in (q_raw, unquote(q_raw)):
                qh = query_hash(q)
                cand = f"{base_low}__q{qh}"
                if cand in directus_exact:
                    hit = directus_exact[cand]
                    out_stem = cand
                    break

        if hit is None and base_low in directus_exact:
            hit = directus_exact[base_low]
            out_stem = base_low

        if hit is None and base_low in directus_by_id:
            hit = directus_by_id[base_low][0][3]
            out_stem = base_low

        if hit is None:
            missing_directus.add(asset_id)
            out_url = f"/panel/public/rutas-naturales/assets/{asset_id}"
            directus_map[key] = out_url
            return out_url

        if hit not in directus_ext_cache:
            directus_ext_cache[hit] = detect_ext(hit)
        ext = directus_ext_cache[hit]
        dst_rel = f"panel/public/rutas-naturales/assets/{out_stem}{ext}"
        media_tasks.setdefault(dst_rel, hit)
        out_url = "/" + dst_rel
        directus_map[key] = out_url
        return out_url

    def resolve_upload(rel_after_uploads: str) -> str:
        decoded = unquote(rel_after_uploads).replace("\\", "/").lstrip("/")
        decoded = re.sub(r"/+", "/", decoded)
        low = decoded.lower()

        hit = upload_exact.get(low)
        dst_rel = f"panel/public/uploads/rutas-naturales/{decoded}"

        if hit is None:
            base = posixpath.basename(low)
            candidates = upload_by_name.get(base)
            if candidates:
                hit = candidates[0][2]
            else:
                missing_uploads.add(decoded)
                return f"/panel/public/uploads/rutas-naturales/{decoded}"

        media_tasks.setdefault(dst_rel, hit)
        return "/" + dst_rel

    def process_markup(text: str, cur_rel_dir: str, is_css: bool = False) -> str:
        text = rewrite_text_common(text)

        # Resolve Directus asset URLs (replace extensionless / ?key=... with real .jpg/.png)
        def _rep_directus(m):
            return resolve_directus(m.group(1), m.group(2) or "")
        text = DIRECTUS_REF_RE.sub(_rep_directus, text)

        # Resolve Upload asset URLs (and queue only referenced files)
        def _rep_upload(m):
            return resolve_upload(m.group(1))
        text = UPLOAD_REF_RE.sub(_rep_upload, text)

        if not is_css:
            # Fix inline JS basePath = "/"
            rel_root = rel_prefix_to_root(cur_rel_dir)
            text = BASE_PATH_RE.sub(lambda m: f'{m.group(1)}{m.group(2)}{rel_root}{m.group(2)}', text)

            # Convert root-relative HTML attributes to relative paths
            def _rep_attr(m):
                attr, quote, path = m.group(1), m.group(2), m.group(3)
                # Strip duplicate leading slashes already prevented by regex
                rel_url = to_relative_url(path, cur_rel_dir)
                return f"{attr}{quote}{rel_url}{quote}"
            text = ATTR_ROOT_RE.sub(_rep_attr, text)

        # Convert root-relative CSS url(...) to relative paths (works for both CSS files and inline styles)
        def _rep_css_url(m):
            quote, path = m.group(1), m.group(2)
            rel_url = to_relative_url(path, cur_rel_dir)
            return f"url({quote}{rel_url}{quote})"
        text = CSS_URL_ROOT_RE.sub(_rep_css_url, text)

        return text

    # 1. Copy and rewrite assets/ (skip __q* duplicate CSS/JS)
    print("Processing assets/ and dist/...")
    assets_src = os.path.join(src_root, "assets")
    for dp, _, fns in os.walk(assets_src):
        for fn in fns:
            if QUERY_HASH_RE.search(fn) or QUERY_HASH_RE.search(dp):
                continue
            src_fp = os.path.join(dp, fn)
            rel = os.path.relpath(src_fp, src_root).replace("\\", "/")
            dst_fp = os.path.join(out_root, *rel.split("/"))
            ext = os.path.splitext(fn)[1].lower()
            if ext == ".css":
                os.makedirs(os.path.dirname(dst_fp), exist_ok=True)
                with open(src_fp, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
                rel_dir = posixpath.dirname(rel)
                txt = process_markup(txt, rel_dir, is_css=True)
                with open(dst_fp, "w", encoding="utf-8") as f:
                    f.write(txt)
            elif ext in (".jpg", ".jpeg", ".png"):
                media_tasks.setdefault(rel, src_fp)
            else:
                os.makedirs(os.path.dirname(dst_fp), exist_ok=True)
                shutil.copy2(src_fp, dst_fp)

    # Copy single canonical dist/main.js
    dist_main_src = os.path.join(src_root, "dist", "main.js")
    if os.path.isfile(dist_main_src):
        dst_fp = os.path.join(out_root, "dist", "main.js")
        os.makedirs(os.path.dirname(dst_fp), exist_ok=True)
        with open(dist_main_src, "r", encoding="utf-8", errors="ignore") as f:
            txt = rewrite_text_common(f.read())
        with open(dst_fp, "w", encoding="utf-8") as f:
            f.write(txt)

    # Copy favicon.ico and root img/ if present
    favicon_src = os.path.join(src_root, "favicon.ico")
    if os.path.isfile(favicon_src):
        shutil.copy2(favicon_src, os.path.join(out_root, "favicon.ico"))

    img_src = os.path.join(src_root, "img")
    if os.path.isdir(img_src):
        for dp, _, fns in os.walk(img_src):
            for fn in fns:
                if QUERY_HASH_RE.search(fn) or QUERY_HASH_RE.search(dp):
                    continue
                src_fp = os.path.join(dp, fn)
                rel = os.path.relpath(src_fp, src_root).replace("\\", "/")
                ext = os.path.splitext(fn)[1].lower()
                if ext in (".jpg", ".jpeg", ".png"):
                    media_tasks.setdefault(rel, src_fp)
                else:
                    dst_fp = os.path.join(out_root, *rel.split("/"))
                    os.makedirs(os.path.dirname(dst_fp), exist_ok=True)
                    shutil.copy2(src_fp, dst_fp)

    # 2. Process HTML pages (root index.html + selected languages)
    print("Rewriting HTML pages and collecting referenced media...")
    html_count = 0
    html_files = []

    root_index = os.path.join(src_root, "index.html")
    if os.path.isfile(root_index):
        html_files.append(root_index)

    for lang in langs:
        lang_dir = os.path.join(src_root, lang)
        if not os.path.isdir(lang_dir):
            continue
        for dp, _, fns in os.walk(lang_dir):
            if QUERY_HASH_RE.search(dp):
                continue
            for fn in fns:
                if QUERY_HASH_RE.search(fn):
                    continue
                if fn.lower().endswith((".html", ".htm")):
                    html_files.append(os.path.join(dp, fn))

    for src_fp in html_files:
        rel = os.path.relpath(src_fp, src_root).replace("\\", "/")
        rel_dir = posixpath.dirname(rel)
        dst_fp = os.path.join(out_root, *rel.split("/"))
        os.makedirs(os.path.dirname(dst_fp), exist_ok=True)
        with open(src_fp, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
        txt = process_markup(txt, rel_dir, is_css=False)
        with open(dst_fp, "w", encoding="utf-8") as f:
            f.write(txt)
        html_count += 1

    print(f"Processed {html_count} HTML pages. Queued {len(media_tasks)} unique referenced media files.")

    # 3. Copy & optimize queued media in parallel
    tasks = [
        (src_fp, os.path.join(out_root, *dst_rel.split("/")), args.max_dim, args.jpeg_quality, optimize_images, 15_000)
        for dst_rel, src_fp in media_tasks.items()
    ]
    total_src_b = 0
    total_dst_b = 0
    done = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(optimize_and_copy, t) for t in tasks]
        for fut in as_completed(futures):
            sb, db = fut.result()
            total_src_b += sb
            total_dst_b += db
            done += 1
            if done % 500 == 0 or done == len(tasks):
                print(
                    f"  Media {done}/{len(tasks)} "
                    f"({total_src_b/1024/1024:.1f} MB -> {total_dst_b/1024/1024:.1f} MB)"
                )

    # 4. Write GitHub Pages support files
    open(os.path.join(out_root, ".nojekyll"), "w", encoding="utf-8").close()
    write_404_page(out_root)

    # 5. Final report
    out_files = 0
    out_bytes = 0
    for dp, _, fns in os.walk(out_root):
        for fn in fns:
            out_files += 1
            out_bytes += os.path.getsize(os.path.join(dp, fn))

    out_mb = out_bytes / 1024 / 1024
    print("\n=== BUILD COMPLETE ===")
    print(f"Output directory : {out_root}")
    print(f"HTML pages       : {html_count}")
    print(f"Total files      : {out_files}")
    print(f"Media optimized  : {total_src_b/1024/1024:.2f} MB -> {total_dst_b/1024/1024:.2f} MB")
    print(f"Total site size  : {out_mb:.2f} MB ({out_mb/1024:.2f} GB)")
    print(f"Missing Directus : {len(missing_directus)} | Missing Uploads: {len(missing_uploads)}")
    if out_mb <= 1024:
        print("GitHub Pages OK  : Fits under the 1 GB limit!")
    else:
        print("WARNING          : Exceeds GitHub Pages' 1 GB limit! Try --langs es or lower --jpeg-quality / --max-dim.")


if __name__ == "__main__":
    main()
