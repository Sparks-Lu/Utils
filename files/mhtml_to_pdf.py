"""Convert MHTML/MHT web archives to PDF using headless Chromium.

MHTML is a MIME container holding the page HTML plus images, CSS and fonts.
The archive is unpacked to a temporary folder, resource URLs are rewritten to
the extracted files, and the reconstructed page is printed with Playwright.

MHTML files can contain scripts. Only convert archives you trust; they are
rendered in a local headless browser.

Install:
    pip install playwright
    playwright install chromium

Examples:
    python mhtml_to_pdf.py page.mhtml
    python mhtml_to_pdf.py page.mhtml -o page.pdf
    python mhtml_to_pdf.py captures/ --recursive -o pdfs/
    python mhtml_to_pdf.py page.mhtml --wait 2 --format Letter --landscape
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import html as html_module
import http.server
import math
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin, urlparse

MHTML_SUFFIXES = {".mhtml", ".mht"}

_EXTENSIONS = {
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "text/xhtml": ".html",
    "text/css": ".css",
    "text/plain": ".txt",
    "application/javascript": ".js",
    "text/javascript": ".js",
    "application/json": ".json",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/pjpeg": ".jpg",
    "image/png": ".png",
    "image/x-png": ".png",
    "image/gif": ".gif",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "image/vnd.microsoft.icon": ".ico",
    "font/woff": ".woff",
    "font/woff2": ".woff2",
    "font/ttf": ".ttf",
    "font/otf": ".otf",
    "application/font-woff": ".woff",
    "application/font-woff2": ".woff2",
    "application/x-font-ttf": ".ttf",
    "application/vnd.ms-fontobject": ".eot",
}

# Used to stop attribute regexes from matching inside data-* or aria-* names.
_ATTR_PREFIX = r"(?<![\w-])"

_SRCSET_RE = re.compile(
    rf"(?is){_ATTR_PREFIX}srcset\s*=\s*"
    r'(?:"(?P<double>[^"]*)"|\'(?P<single>[^\']*)\'|(?P<bare>[^\s>]+))'
)
_CSS_URL_RE = re.compile(
    r"(?is)url\(\s*(?:"
    r"(?P<entity_double>&quot;|&#0*34;|&#x0*22;)(?P<entity_double_value>.*?)(?P=entity_double)"
    r"|(?P<entity_single>&#0*39;|&#x0*27;)(?P<entity_single_value>.*?)(?P=entity_single)"
    r"|\"(?P<double>[^\"]*)\"|'(?P<single>[^']*)'|(?P<bare>[^)\s]*)"
    r")\s*\)"
)
_CSS_IMPORT_RE = re.compile(
    r'(?is)(?P<prefix>@import\s+)(?:"(?P<double>[^"]*)"|\'(?P<single>[^\']*)\')'
)
_CSS_CHARSET_RE = re.compile(r"(?is)^\s*@charset\s+([\"']).*?\1\s*;")
_BASE_TAG_RE = re.compile(r"(?is)<base\b[^>]*>")
_BASE_HREF_RE = re.compile(
    r'(?is)<base\b[^>]*(?<![\w-])href\s*=\s*'
    r'(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))'
)
_LINK_TAG_RE = re.compile(r"(?is)<link\b[^>]*>")
_ANCHOR_TAG_RE = re.compile(r"(?is)<(?:a|area)\b[^>]*>")
_SVG_REF_TAG_RE = re.compile(r"(?is)<(?:use|image|feimage)\b[^>]*>")
_SCRIPT_OPEN_RE = re.compile(r"(?is)<script\b[^>]*>")
_SCRIPT_BLOCK_RE = re.compile(r"(?is)<script\b[^>]*>.*?</script\s*>")
_META_CHARSET_RE = re.compile(
    r"(?is)(<meta[^>]*charset\s*=\s*[\"']?\s*)[A-Za-z0-9._:-]+"
)
_HTML_CHARSET_RE = re.compile(
    rb"(?is)<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9._:-]+)"
)
_CSS_CHARSET_SNIFF_RE = re.compile(
    rb"(?is)^\s*@charset\s+[\"']([^\"']+)[\"']"
)

_SKIP_URL_PREFIXES = (
    "#",
    "data:",
    "blob:",
    "javascript:",
    "mailto:",
    "tel:",
    "about:",
)


@dataclass
class Part:
    index: int
    content_type: str
    data: bytes
    charset: str | None
    content_location: str | None
    content_id: str | None
    is_html: bool = False
    is_css: bool = False
    local_name: str = ""
    keys: set[str] = field(default_factory=set)


@dataclass
class Archive:
    base_url: str
    root: Part
    parts: list[Part]
    html_parts: list[Part]


@dataclass
class RenderOptions:
    page_format: str = "A4"
    landscape: bool = False
    margin: str = "10mm"
    wait: float = 0.0
    prefer_css_page_size: bool = False
    keep_html: bool = False
    overwrite: bool = False


def _decode_bytes(data: bytes, charset: str | None) -> str:
    charset = charset or "utf-8"
    try:
        text = data.decode(charset)
    except (LookupError, UnicodeDecodeError):
        text = data.decode("utf-8", errors="replace")
    return text.lstrip("\ufeff")


def _sniff_charset(data: bytes, is_css: bool) -> str:
    pattern = _CSS_CHARSET_SNIFF_RE if is_css else _HTML_CHARSET_RE
    match = pattern.search(data[:8192])
    if match:
        return match.group(1).decode("ascii", errors="ignore")
    return "utf-8"


def _part_text(part: Part) -> str:
    charset = part.charset
    if not charset and part.is_html:
        charset = _sniff_charset(part.data, is_css=False)
    elif not charset and part.is_css:
        charset = _sniff_charset(part.data, is_css=True)
    return _decode_bytes(part.data, charset)


def _basename(url: str | None) -> str:
    if not url:
        return ""
    path = urlparse(url).path or url
    return unquote(re.split(r"[\\/]", path)[-1])


def _url_keys(value: str | None, base_url: str | None) -> set[str]:
    """Return lookup variants for a URL taken from HTML/CSS or a header."""
    if not value:
        return set()
    value = html_module.unescape(str(value)).strip()
    if value.startswith(_SKIP_URL_PREFIXES):
        return set()

    keys: set[str] = set()

    def add(candidate: str | None) -> None:
        if not candidate:
            return
        candidate = candidate.strip()
        if not candidate:
            return
        keys.add(candidate)
        without_fragment, _ = urldefrag(candidate)
        if without_fragment:
            keys.add(without_fragment)
        keys.add(unquote(candidate))
        if without_fragment:
            keys.add(unquote(without_fragment))

        parsed = urlparse(candidate)
        if parsed.scheme and parsed.netloc:
            normalized = parsed._replace(
                scheme=parsed.scheme.lower(), netloc=parsed.netloc.lower()
            ).geturl()
            keys.add(normalized)
            keys.add(urldefrag(normalized)[0])
            if parsed.scheme in ("http", "https"):
                other_scheme = "https" if parsed.scheme == "http" else "http"
                keys.add(parsed._replace(scheme=other_scheme).geturl())
        if parsed.query:
            without_query = parsed._replace(query="").geturl()
            keys.add(without_query)
            keys.add(urldefrag(without_query)[0])

    add(value)
    if base_url:
        add(urljoin(base_url, value))
    if value.startswith("//"):
        add("https:" + value)
        add("http:" + value)
    if value.startswith("cid:"):
        add(value[4:])
    return {key for key in keys if key}


def _part_keys(part: Part, archive_base: str) -> set[str]:
    keys = _url_keys(part.content_location, archive_base)
    if part.content_id:
        content_id = part.content_id.strip().strip("<>").strip('"')
        keys.update({content_id, f"cid:{content_id}", f"<{content_id}>"})
    return keys


def _select_root_html(
    html_parts: list[Part], snapshot_url: str | None, archive_base: str
) -> Part:
    if snapshot_url:
        wanted = _url_keys(snapshot_url, archive_base)
        for part in html_parts:
            if part.keys & wanted:
                return part
    # Chrome puts the top-level document first; this is the best fallback for
    # archives without Snapshot-Content-Location (e.g. some Word exports).
    return html_parts[0]


def parse_mhtml(path: Path) -> Archive:
    with path.open("rb") as handle:
        message = BytesParser(policy=policy.default).parse(handle)

    snapshot_url = message.get("Snapshot-Content-Location")
    if snapshot_url:
        snapshot_url = str(snapshot_url).strip() or None
    content_base = message.get("Content-Base")
    if content_base:
        content_base = str(content_base).strip() or None
    source_uri = path.resolve().as_uri()
    archive_base = snapshot_url or content_base or source_uri

    parts: list[Part] = []
    for index, mime_part in enumerate(message.walk()):
        if mime_part.is_multipart():
            continue
        content_type = mime_part.get_content_type().lower()
        if content_type == "message/rfc822":
            continue

        try:
            payload = mime_part.get_payload(decode=True)
        except Exception:
            payload = None
        if payload is None:
            raw = mime_part.get_payload()
            if isinstance(raw, str):
                payload = raw.encode(mime_part.get_content_charset() or "utf-8", "replace")
            else:
                payload = b""
        elif isinstance(payload, str):
            payload = payload.encode(mime_part.get_content_charset() or "utf-8", "replace")
        elif not isinstance(payload, bytes):
            payload = bytes(payload)

        content_location = mime_part.get("Content-Location")
        content_id = mime_part.get("Content-ID")
        part = Part(
            index=index,
            content_type=content_type,
            data=payload,
            charset=mime_part.get_content_charset(),
            content_location=str(content_location).strip() if content_location else None,
            content_id=str(content_id).strip() if content_id else None,
            is_html=content_type in ("text/html", "application/xhtml+xml", "text/xhtml"),
            is_css=content_type == "text/css",
        )
        part.keys = _part_keys(part, archive_base)
        parts.append(part)

    if not parts:
        raise ValueError("No MIME parts found in the MHTML file.")
    html_parts = [part for part in parts if part.is_html]
    if not html_parts:
        raise ValueError("The MHTML file does not contain an HTML part.")

    root = _select_root_html(html_parts, snapshot_url, archive_base)
    return Archive(
        base_url=archive_base, root=root, parts=parts, html_parts=html_parts
    )


def _part_base_url(part: Part, archive_base: str) -> str:
    if part.content_location:
        return urljoin(archive_base, part.content_location)
    return archive_base


def _extension_for(part: Part) -> str:
    content_type = part.content_type.lower()
    generic_types = {"application/octet-stream", "text/plain"}
    if content_type in _EXTENSIONS and content_type not in generic_types:
        return _EXTENSIONS[content_type]

    if part.content_location:
        suffix = Path(urlparse(part.content_location).path).suffix
        if suffix and re.fullmatch(r"\.[A-Za-z0-9]{1,8}", suffix):
            return suffix.lower()

    if content_type in _EXTENSIONS:
        return _EXTENSIONS[content_type]
    guessed = mimetypes.guess_extension(content_type)
    if guessed:
        return ".jpg" if guessed == ".jpe" else guessed
    return ".bin"


def _assign_local_names(parts: list[Part]) -> None:
    for part in parts:
        if part.is_html:
            part.local_name = f"page_{part.index:04d}.html"
        else:
            part.local_name = f"asset_{part.index:04d}{_extension_for(part)}"


def _local_url(
    raw_url: str,
    base_url: str,
    lookup: dict[str, Part],
    basename_map: dict[str, set[str]],
) -> str | None:
    raw_url = html_module.unescape(str(raw_url)).strip()
    if len(raw_url) >= 2 and raw_url[0] == raw_url[-1] and raw_url[0] in "\"'":
        raw_url = raw_url[1:-1].strip()
    if not raw_url or raw_url.startswith(_SKIP_URL_PREFIXES):
        return None

    _, fragment = urldefrag(raw_url)
    for key in _url_keys(raw_url, base_url):
        part = lookup.get(key)
        if part is not None:
            return part.local_name + (f"#{fragment}" if fragment else "")

    # Last resort for exports such as Word MHT, where Content-Location is an
    # absolute file:/// path but the HTML references just "image001.png".
    # Do not apply it to external http(s) URLs: a same-named image from another
    # site must not silently replace an uncaptured remote resource.
    parsed = urlparse(raw_url)
    is_relative = not parsed.scheme and not raw_url.startswith("//")
    is_local = parsed.scheme.lower() == "file" or bool(
        re.match(r"^[A-Za-z]:[\\/]", raw_url)
    )
    if is_relative or is_local:
        path = parsed.path or raw_url
        name = unquote(re.split(r"[\\/]", path)[-1])
        matches = basename_map.get(name) or basename_map.get(name.lower())
        if matches and len(matches) == 1:
            local_name = next(iter(matches))
            return local_name + (f"#{fragment}" if fragment else "")
    return None


def _attr_pattern(names: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(
        rf"(?is){_ATTR_PREFIX}(?P<name>{'|'.join(map(re.escape, names))})\s*=\s*"
        r'(?:"(?P<double>[^"]*)"|\'(?P<single>[^\']*)\'|(?P<bare>[^\s>]+))'
    )


def _rewrite_url_attrs(
    text: str,
    names: tuple[str, ...],
    base_url: str,
    lookup: dict[str, Part],
    basename_map: dict[str, set[str]],
) -> str:
    if not names:
        return text
    pattern = _attr_pattern(names)

    def replace(match: re.Match[str]) -> str:
        name = match.group("name")
        if match.group("double") is not None:
            quote, value = '"', match.group("double")
        elif match.group("single") is not None:
            quote, value = "'", match.group("single")
        else:
            quote, value = "", match.group("bare")

        local_url = _local_url(value, base_url, lookup, basename_map)
        if local_url is None:
            return match.group(0)
        return f"{name}={quote}{local_url}{quote}"

    return pattern.sub(replace, text)


def _rewrite_anchor_links(text: str, base_url: str) -> str:
    """Keep PDF hyperlinks pointing at the original site, not 127.0.0.1."""
    pattern = _attr_pattern(("href",))

    def rewrite_tag(tag: str) -> str:
        def replace(match: re.Match[str]) -> str:
            if match.group("double") is not None:
                quote, value = '"', match.group("double")
            elif match.group("single") is not None:
                quote, value = "'", match.group("single")
            else:
                quote, value = "", match.group("bare")

            value = html_module.unescape(value).strip()
            if not value or value.startswith(_SKIP_URL_PREFIXES):
                return match.group(0)
            parsed = urlparse(value)
            if parsed.scheme and parsed.scheme.lower() not in (
                "http",
                "https",
                "ftp",
                "file",
            ):
                return match.group(0)

            absolute = urljoin(base_url, value)
            if absolute == value:
                return match.group(0)
            escaped = html_module.escape(absolute, quote=True)
            output_quote = quote or '"'
            return f"href={output_quote}{escaped}{output_quote}"

        return pattern.sub(replace, tag)

    return _ANCHOR_TAG_RE.sub(lambda match: rewrite_tag(match.group(0)), text)


def _rewrite_srcset(
    text: str,
    base_url: str,
    lookup: dict[str, Part],
    basename_map: dict[str, set[str]],
) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group("double") is not None:
            quote, value = '"', match.group("double")
        elif match.group("single") is not None:
            quote, value = "'", match.group("single")
        else:
            quote, value = "", match.group("bare")

        # Commas inside data: URIs make them unsafe to split; leave such values
        # alone (they are already self-contained).
        if "data:" in value:
            return match.group(0)

        rewritten = []
        for candidate in value.split(","):
            candidate = candidate.strip()
            if not candidate:
                continue
            pieces = candidate.split()
            local_url = _local_url(pieces[0], base_url, lookup, basename_map)
            if local_url is not None:
                pieces[0] = local_url
            rewritten.append(" ".join(pieces))
        if not rewritten:
            return match.group(0)
        return f"srcset={quote}{', '.join(rewritten)}{quote}"

    return _SRCSET_RE.sub(replace, text)


def _rewrite_css(
    text: str,
    base_url: str,
    lookup: dict[str, Part],
    basename_map: dict[str, set[str]],
) -> str:
    # Everything is written back as UTF-8, so any original @charset is stale.
    text = _CSS_CHARSET_RE.sub("", text, count=1)

    def replace_url(match: re.Match[str]) -> str:
        if match.group("entity_double") is not None:
            quote, value = "", match.group("entity_double_value")
        elif match.group("entity_single") is not None:
            quote, value = "", match.group("entity_single_value")
        elif match.group("double") is not None:
            quote, value = '"', match.group("double")
        elif match.group("single") is not None:
            quote, value = "'", match.group("single")
        else:
            quote, value = "", match.group("bare")

        local_url = _local_url(value, base_url, lookup, basename_map)
        if local_url is None:
            return match.group(0)
        return f"url({quote}{local_url}{quote})"

    def replace_import(match: re.Match[str]) -> str:
        if match.group("double") is not None:
            quote, value = '"', match.group("double")
        else:
            quote, value = "'", match.group("single")
        local_url = _local_url(value, base_url, lookup, basename_map)
        if local_url is None:
            return match.group(0)
        return f"{match.group('prefix')}{quote}{local_url}{quote}"

    text = _CSS_URL_RE.sub(replace_url, text)
    return _CSS_IMPORT_RE.sub(replace_import, text)


def _outside_scripts(text: str, transform) -> str:
    output: list[str] = []
    position = 0
    for match in _SCRIPT_BLOCK_RE.finditer(text):
        output.append(transform(text[position:match.start()]))
        output.append(match.group(0))
        position = match.end()
    output.append(transform(text[position:]))
    return "".join(output)


def _ensure_utf8_meta(text: str) -> str:
    if _HTML_CHARSET_RE.search(text.encode("utf-8", errors="ignore")):
        return _META_CHARSET_RE.sub(r"\1utf-8", text)

    meta = '<meta charset="utf-8">'
    head = re.search(r"(?is)<head\b[^>]*>", text)
    if head:
        return text[:head.end()] + meta + text[head.end():]

    # Keep the doctype first so the page stays in standards mode.
    insert_at = 0
    doctype = re.match(r"(?is)\s*<!doctype[^>]*>", text)
    if doctype:
        insert_at = doctype.end()
    html_tag = re.match(r"(?is)\s*<html\b[^>]*>", text[insert_at:])
    if html_tag:
        insert_at += html_tag.end()
    return text[:insert_at] + meta + text[insert_at:]


def _rewrite_html(
    text: str,
    base_url: str,
    lookup: dict[str, Part],
    basename_map: dict[str, set[str]],
) -> str:
    base_match = _BASE_HREF_RE.search(text)
    if base_match:
        base_value = next(
            (group for group in base_match.groups() if group is not None), ""
        )
        base_url = urljoin(base_url, html_module.unescape(base_value).strip())

    text = _BASE_TAG_RE.sub("", text)
    text = _ensure_utf8_meta(text)
    text = _outside_scripts(
        text, lambda chunk: _rewrite_anchor_links(chunk, base_url)
    )
    text = _LINK_TAG_RE.sub(
        lambda match: _rewrite_url_attrs(
            match.group(0), ("href",), base_url, lookup, basename_map
        ),
        text,
    )
    text = _SVG_REF_TAG_RE.sub(
        lambda match: _rewrite_url_attrs(
            match.group(0), ("href", "xlink:href"), base_url, lookup, basename_map
        ),
        text,
    )
    text = _SCRIPT_OPEN_RE.sub(
        lambda match: _rewrite_url_attrs(
            match.group(0), ("src",), base_url, lookup, basename_map
        ),
        text,
    )
    text = _outside_scripts(
        text,
        lambda chunk: _rewrite_url_attrs(
            chunk, ("src", "poster", "background", "data"), base_url, lookup, basename_map
        ),
    )
    text = _outside_scripts(
        text,
        lambda chunk: _rewrite_srcset(chunk, base_url, lookup, basename_map),
    )
    text = _outside_scripts(
        text,
        lambda chunk: _rewrite_css(chunk, base_url, lookup, basename_map),
    )
    return text


def write_archive(archive: Archive, output_dir: Path) -> None:
    lookup: dict[str, Part] = {}
    basename_map: dict[str, set[str]] = defaultdict(set)
    for part in archive.parts:
        for key in part.keys:
            lookup.setdefault(key, part)
        name = _basename(part.content_location)
        if name:
            basename_map[name].add(part.local_name)
            basename_map[name.lower()].add(part.local_name)

    # Non-HTML assets first so the files exist when the browser loads the page.
    # HTML is still rewritten below; the order only affects file creation.
    for part in archive.parts:
        if part.is_html:
            continue
        data = part.data
        if part.is_css:
            css = _rewrite_css(
                _part_text(part),
                _part_base_url(part, archive.base_url),
                lookup,
                basename_map,
            )
            data = css.encode("utf-8")
        (output_dir / part.local_name).write_bytes(data)

    for part in archive.html_parts:
        page = _rewrite_html(
            _part_text(part),
            _part_base_url(part, archive.base_url),
            lookup,
            basename_map,
        )
        (output_dir / part.local_name).write_text(page, encoding="utf-8")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".woff": "font/woff",
        ".woff2": "font/woff2",
        ".ttf": "font/ttf",
        ".otf": "font/otf",
        ".avif": "image/avif",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
    }

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        pass


@contextlib.contextmanager
def _serve_directory(directory: Path):
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, name="mhtml-http", daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def render_pdf(
    browser,
    root_html: Path,
    pdf_path: Path,
    options: RenderOptions,
) -> None:
    temporary_pdf = pdf_path.with_name(f".{pdf_path.name}.{os.getpid()}.part")
    try:
        with _serve_directory(root_html.parent) as server_url:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            try:
                try:
                    page.goto(
                        f"{server_url}/{root_html.name}",
                        wait_until="load",
                        timeout=60_000,
                    )
                except Exception as exc:
                    # A missing/unreachable external asset can keep the load
                    # event pending. Print the captured DOM instead of failing.
                    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

                    if not isinstance(exc, PlaywrightTimeoutError):
                        raise
                    print("  Warning: page load timed out; printing current DOM", file=sys.stderr)
                try:
                    page.evaluate("async () => { await document.fonts.ready; }")
                except Exception:
                    pass
                if options.wait > 0:
                    page.wait_for_timeout(int(options.wait * 1000))

                page.pdf(
                    path=str(temporary_pdf),
                    format=options.page_format,
                    landscape=options.landscape,
                    print_background=True,
                    prefer_css_page_size=options.prefer_css_page_size,
                    margin={
                        "top": options.margin,
                        "bottom": options.margin,
                        "left": options.margin,
                        "right": options.margin,
                    },
                )
            finally:
                context.close()
        os.replace(temporary_pdf, pdf_path)
    finally:
        if temporary_pdf.exists():
            temporary_pdf.unlink()


def convert_file(
    source: Path, target: Path, options: RenderOptions, browser
) -> None:
    archive = parse_mhtml(source)
    _assign_local_names(archive.parts)
    target.parent.mkdir(parents=True, exist_ok=True)

    temp_dir = Path(tempfile.mkdtemp(prefix="mhtml_to_pdf_"))
    try:
        write_archive(archive, temp_dir)
        print(
            f"  {len(archive.parts)} MIME parts, "
            f"{len(archive.html_parts)} HTML, "
            f"{len(archive.parts) - len(archive.html_parts)} assets"
        )
        render_pdf(browser, temp_dir / archive.root.local_name, target, options)
    finally:
        if options.keep_html:
            print(f"  Reconstructed HTML kept at: {temp_dir}")
        else:
            shutil.rmtree(temp_dir, ignore_errors=True)


def _collect_sources(inputs: list[str], recursive: bool) -> list[Path]:
    files: list[Path] = []
    for raw in inputs:
        path = Path(raw).expanduser()
        if not path.exists():
            raise ValueError(f"Input does not exist: {path}")
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.glob("*")
            found = sorted(
                item
                for item in iterator
                if item.is_file() and item.suffix.lower() in MHTML_SUFFIXES
            )
            if not found:
                print(f"Warning: no MHTML/MHT files found in {path}", file=sys.stderr)
            files.extend(found)
        elif path.is_file():
            if path.suffix.lower() not in MHTML_SUFFIXES:
                raise ValueError(f"Not an MHTML/MHT file: {path}")
            files.append(path)
        else:
            raise ValueError(f"Not a file or directory: {path}")

    unique: list[Path] = []
    seen: set[Path] = set()
    for path in files:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


def _plan_jobs(
    sources: list[Path], output: str | None
) -> list[tuple[Path, Path]]:
    if not sources:
        return []

    output_path = Path(output).expanduser() if output else None
    if (
        output_path is not None
        and output_path.suffix.lower() == ".pdf"
        and not output_path.is_dir()
    ):
        if len(sources) != 1:
            raise ValueError(
                "An output .pdf file can only be used with a single input."
            )
        return [(sources[0], output_path)]

    if output_path is not None:
        output_path.mkdir(parents=True, exist_ok=True)
        targets = [output_path / f"{source.stem}.pdf" for source in sources]
    else:
        targets = [source.with_suffix(".pdf") for source in sources]

    seen: dict[Path, Path] = {}
    for source, target in zip(sources, targets):
        key = target.resolve()
        if key in seen:
            raise ValueError(
                f"Output name collision: {source} and {seen[key]} both map to {target}"
            )
        seen[key] = source
    return list(zip(sources, targets))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert MHTML/MHT web archives to PDF using headless Chromium.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Dependencies:\n"
            "  pip install playwright\n"
            "  playwright install chromium\n\n"
            "The output is printed from a temporary local reconstruction of the "
            "archive; remote URLs that were not captured in the MHTML may still "
            "be fetched if the network is available."
        ),
    )
    parser.add_argument(
        "inputs",
        nargs="+",
        help="MHTML/MHT file(s) or folder(s) containing them",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output PDF file (single input) or output directory",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Search input folders recursively",
    )
    parser.add_argument(
        "--format",
        dest="page_format",
        default="A4",
        help="Paper size passed to Chromium (default: A4; e.g. Letter, Legal)",
    )
    parser.add_argument(
        "--landscape",
        action="store_true",
        help="Print in landscape orientation",
    )
    parser.add_argument(
        "--margin",
        default="10mm",
        help="Page margin with units, e.g. 10mm, 0.5in (default: 10mm)",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=0.0,
        help="Extra seconds to wait before printing (default: 0)",
    )
    parser.add_argument(
        "--prefer-css-page-size",
        action="store_true",
        help="Let an @page size in the page CSS override --format",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing PDF files",
    )
    parser.add_argument(
        "--keep-html",
        action="store_true",
        help="Keep the extracted HTML/resources folder for debugging",
    )
    parser.add_argument(
        "--browser-path",
        help="Use a specific Chromium executable instead of Playwright's browser",
    )
    parser.add_argument(
        "--no-sandbox",
        action="store_true",
        help="Disable the Chromium sandbox (needed in some containers; less safe)",
    )
    parser.add_argument("--version", action="version", version="mhtml_to_pdf 1.0")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.wait < 0 or not math.isfinite(args.wait):
        parser.error("--wait must be a finite number greater than or equal to 0")
    args.page_format = args.page_format.strip()
    args.page_format = {
        "a3": "A3",
        "a4": "A4",
        "a5": "A5",
        "letter": "Letter",
        "legal": "Legal",
        "tabloid": "Tabloid",
        "ledger": "Ledger",
    }.get(args.page_format.lower(), args.page_format)
    args.margin = args.margin.strip()
    if not re.fullmatch(r"(?:0|(?:\d+(?:\.\d+)?)(?:mm|cm|in|px|pt))", args.margin):
        parser.error("--margin must be 0 or a number with units, e.g. 10mm")

    try:
        sources = _collect_sources(args.inputs, args.recursive)
        jobs = _plan_jobs(sources, args.output)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not jobs:
        print("No MHTML/MHT files found.")
        return 0

    options = RenderOptions(
        page_format=args.page_format,
        landscape=args.landscape,
        margin=args.margin,
        wait=args.wait,
        prefer_css_page_size=args.prefer_css_page_size,
        keep_html=args.keep_html,
        overwrite=args.overwrite,
    )

    pending: list[tuple[Path, Path]] = []
    for source, target in jobs:
        if target.exists() and not options.overwrite:
            print(f"Skipping (already exists): {target}")
        else:
            pending.append((source, target))

    if not pending:
        return 0

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "Playwright is not installed. Install it with:\n"
            "  pip install playwright\n"
            "  playwright install chromium",
            file=sys.stderr,
        )
        return 2

    failures = 0
    try:
        with sync_playwright() as playwright:
            try:
                launch_options: dict[str, object] = {"headless": True}
                if args.browser_path:
                    launch_options["executable_path"] = args.browser_path
                if args.no_sandbox:
                    launch_options["args"] = ["--no-sandbox"]
                browser = playwright.chromium.launch(**launch_options)
            except Exception as exc:
                print(
                    "Could not launch Chromium. Install it with:\n"
                    "  playwright install chromium\n"
                    "On Linux, missing system libraries can be installed with:\n"
                    "  playwright install-deps chromium\n\n"
                    f"Details: {exc}",
                    file=sys.stderr,
                )
                return 2

            try:
                for source, target in pending:
                    print(f"Converting: {source}")
                    print(f"        to: {target}")
                    try:
                        convert_file(source, target, options, browser)
                    except Exception as exc:
                        failures += 1
                        print(f"  ERROR: {exc}", file=sys.stderr)
            finally:
                browser.close()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if failures:
        print(f"Finished with {failures} failed conversion(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
