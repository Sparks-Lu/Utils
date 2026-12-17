"""Convert MHTML/MHT web archives to editable Word (.docx) documents.

MHTML is a MIME container holding a page's HTML plus images, CSS and fonts.
This script extracts the page, resolves archived images and styles, and builds
a native Word document: headings, paragraphs, lists, tables, links, and images
remain editable.

MHTML files can contain active content. Scripts are never executed. Images
missing from the archive are downloaded over HTTP(S) by default; pass
--no-fetch-images for a fully offline conversion. SVG images (including inline
<svg> elements) are converted to PNG with CairoSVG.

Typography: Chinese text uses 宋体 (SimSun), Latin text and numbers use
Times New Roman, and code/preformatted text uses Consolas. Web page
font-family declarations are ignored.

Install:
    pip install python-docx beautifulsoup4
    pip install pillow cairosvg   # optional: extra raster formats and SVG

Examples:
    python mhtml_to_docx.py page.mhtml
    python mhtml_to_docx.py page.mhtml -o page.docx
    python mhtml_to_docx.py captures/ --recursive -o docs/
    python mhtml_to_docx.py page.mhtml --page-size Letter --landscape
    python mhtml_to_docx.py page.mhtml --no-fetch-images
"""

from __future__ import annotations

import argparse
import base64
import binascii
import copy
import importlib.util
import io
import mimetypes
import os
import re
import sys
import urllib.error
import urllib.request
from collections import defaultdict
from dataclasses import dataclass, field, replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, unquote_to_bytes, urldefrag, urljoin, urlparse

try:
    from bs4 import BeautifulSoup
    from bs4.element import (
        Comment,
        Doctype,
        NavigableString,
        ProcessingInstruction,
        Tag,
    )
    from docx import Document
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.image.image import Image as DocxImage
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Emu, Inches, Pt, RGBColor

    _IMPORT_ERROR: ImportError | None = None
except ImportError as exc:  # pragma: no cover - exercised only without deps
    _IMPORT_ERROR = exc

try:
    from PIL import Image as PILImage
except Exception:  # Pillow is optional
    PILImage = None

try:
    import cairosvg
except Exception:  # CairoSVG (and its native cairo library) is optional
    cairosvg = None

MHTML_SUFFIXES = {".mhtml", ".mht"}

# Document typography: Chinese text in 宋体, Latin text in Times New Roman.
_DEFAULT_CJK_FONT = "宋体"
_DEFAULT_LATIN_FONT = "Times New Roman"
_MONOSPACE_FONT = "Consolas"
_THEME_FONT_ATTRS = (
    "w:asciiTheme",
    "w:hAnsiTheme",
    "w:eastAsiaTheme",
    "w:cstheme",
)

_FETCH_TIMEOUT = 10.0
_FETCH_MAX_BYTES = 25 * 1024 * 1024
_FETCH_MAX_CANDIDATES = 4
_SVG_RASTER_SCALE = 2.0
_SVG_MAX_RASTER_PX = 4096
_FETCH_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

# Lazy-loading attributes used by sites such as Zhihu; original/high-quality
# sources are tried before the displayed src, which is often just a placeholder.
_LAZY_IMAGE_ATTRS = (
    "data-original",
    "data-original-src",
    "data-actualsrc",
    "data-src",
    "data-lazy-src",
    "data-url",
)

# BeautifulSoup's HTML parser lowercases SVG names and attributes. Restore the
# camelCase spellings required by XML/CairoSVG before serializing inline <svg>.
_SVG_TAG_NAMES = {
    "altglyph": "altGlyph",
    "altglyphdef": "altGlyphDef",
    "altglyphitem": "altGlyphItem",
    "animatecolor": "animateColor",
    "animatemotion": "animateMotion",
    "animatetransform": "animateTransform",
    "clippath": "clipPath",
    "feblend": "feBlend",
    "fecolormatrix": "feColorMatrix",
    "fecomponenttransfer": "feComponentTransfer",
    "fecomposite": "feComposite",
    "feconvolvematrix": "feConvolveMatrix",
    "fediffuselighting": "feDiffuseLighting",
    "fedisplacementmap": "feDisplacementMap",
    "fedistantlight": "feDistantLight",
    "fedropshadow": "feDropShadow",
    "feflood": "feFlood",
    "fefunca": "feFuncA",
    "fefuncb": "feFuncB",
    "fefuncg": "feFuncG",
    "fefuncr": "feFuncR",
    "fegaussianblur": "feGaussianBlur",
    "feimage": "feImage",
    "femerge": "feMerge",
    "femergenode": "feMergeNode",
    "femorphology": "feMorphology",
    "feoffset": "feOffset",
    "fepointlight": "fePointLight",
    "fespecularlighting": "feSpecularLighting",
    "fespotlight": "feSpotLight",
    "fetile": "feTile",
    "feturbulence": "feTurbulence",
    "foreignobject": "foreignObject",
    "glyphref": "glyphRef",
    "lineargradient": "linearGradient",
    "radialgradient": "radialGradient",
    "textpath": "textPath",
}
_SVG_ATTR_NAMES = {
    "attributename": "attributeName",
    "attributetype": "attributeType",
    "basefrequency": "baseFrequency",
    "calcmode": "calcMode",
    "clippathunits": "clipPathUnits",
    "diffuseconstant": "diffuseConstant",
    "filterunits": "filterUnits",
    "gradienttransform": "gradientTransform",
    "gradientunits": "gradientUnits",
    "keypoints": "keyPoints",
    "keysplines": "keySplines",
    "keytimes": "keyTimes",
    "lengthadjust": "lengthAdjust",
    "limitingconeangle": "limitingConeAngle",
    "markerheight": "markerHeight",
    "markerunits": "markerUnits",
    "markerwidth": "markerWidth",
    "maskcontentunits": "maskContentUnits",
    "maskunits": "maskUnits",
    "numoctaves": "numOctaves",
    "pathlength": "pathLength",
    "patterncontentunits": "patternContentUnits",
    "patterntransform": "patternTransform",
    "patternunits": "patternUnits",
    "pointsatx": "pointsAtX",
    "pointsaty": "pointsAtY",
    "pointsatz": "pointsAtZ",
    "preservealpha": "preserveAlpha",
    "preserveaspectratio": "preserveAspectRatio",
    "primitiveunits": "primitiveUnits",
    "refx": "refX",
    "refy": "refY",
    "repeatcount": "repeatCount",
    "repeatdur": "repeatDur",
    "requiredextensions": "requiredExtensions",
    "requiredfeatures": "requiredFeatures",
    "specularconstant": "specularConstant",
    "specularexponent": "specularExponent",
    "spreadmethod": "spreadMethod",
    "startoffset": "startOffset",
    "stddeviation": "stdDeviation",
    "surfacescale": "surfaceScale",
    "systemlanguage": "systemLanguage",
    "tablevalues": "tableValues",
    "targetx": "targetX",
    "targety": "targetY",
    "textlength": "textLength",
    "viewbox": "viewBox",
    "viewtarget": "viewTarget",
    "xchannelselector": "xChannelSelector",
    "ychannelselector": "yChannelSelector",
    "zoomandpan": "zoomAndPan",
}
_SVG_OPEN_TAG_RE = re.compile(
    r"<svg\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*>", re.IGNORECASE | re.DOTALL
)

# Collapse HTML whitespace, but keep non-breaking spaces intact.
_ASCII_WS_RE = re.compile(r"[ \t\r\n\f\v]+")
_CSS_LENGTH_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*([a-z%]*)$", re.IGNORECASE
)

if _IMPORT_ERROR is None:
    _ALIGN_MAP = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "start": WD_ALIGN_PARAGRAPH.LEFT,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "end": WD_ALIGN_PARAGRAPH.RIGHT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
else:  # keep --help/--version working when dependencies are missing
    _ALIGN_MAP = {}

_CSS_NAMED_COLORS = {
    "black": "000000",
    "silver": "C0C0C0",
    "gray": "808080",
    "grey": "808080",
    "white": "FFFFFF",
    "maroon": "800000",
    "red": "FF0000",
    "purple": "800080",
    "fuchsia": "FF00FF",
    "magenta": "FF00FF",
    "green": "008000",
    "lime": "00FF00",
    "olive": "808000",
    "yellow": "FFFF00",
    "navy": "000080",
    "blue": "0000FF",
    "teal": "008080",
    "aqua": "00FFFF",
    "cyan": "00FFFF",
    "orange": "FFA500",
    "brown": "A52A2A",
    "pink": "FFC0CB",
    "gold": "FFD700",
    "beige": "F5F5DC",
    "ivory": "FFFFF0",
    "khaki": "F0E68C",
    "lavender": "E6E6FA",
    "lightgray": "D3D3D3",
    "lightgrey": "D3D3D3",
    "darkgray": "A9A9A9",
    "darkgrey": "A9A9A9",
    "darkblue": "00008B",
    "darkgreen": "006400",
    "darkred": "8B0000",
    "lightblue": "ADD8E6",
    "lightgreen": "90EE90",
    "lightyellow": "FFFFE0",
    "crimson": "DC143C",
    "indigo": "4B0082",
    "violet": "EE82EE",
    "turquoise": "40E0D0",
    "coral": "FF7F50",
    "salmon": "FA8072",
    "tan": "D2B48C",
    "wheat": "F5DEB3",
    "whitesmoke": "F5F5F5",
    "gainsboro": "DCDCDC",
    "steelblue": "4682B4",
    "royalblue": "4169E1",
    "dodgerblue": "1E90FF",
    "forestgreen": "228B22",
    "seagreen": "2E8B57",
    "tomato": "FF6347",
    "orangered": "FF4500",
    "plum": "DDA0DD",
    "orchid": "DA70D6",
    "skyblue": "87CEEB",
    "slategray": "708090",
    "slategrey": "708090",
}

# HTML <font size="1..7"> mapped to CSS pixels.
_HTML_FONT_SIZES = {1: 10, 2: 13, 3: 16, 4: 18, 5: 24, 6: 32, 7: 48}

_FONT_SIZE_KEYWORDS = {
    "xx-small": 7.0,
    "x-small": 8.0,
    "small": 9.5,
    "medium": 11.0,
    "large": 13.0,
    "x-large": 16.0,
    "xx-large": 20.0,
}

_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "body",
    "caption",
    "center",
    "dd",
    "details",
    "dialog",
    "div",
    "dl",
    "dt",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hgroup",
    "hr",
    "html",
    "legend",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "summary",
    "table",
    "ul",
}

# Elements whose content is never rendered into the document.
_SKIP_TAGS = {
    "applet",
    "area",
    "audio",
    "base",
    "button",
    "canvas",
    "embed",
    "form",
    "frame",
    "frameset",
    "head",
    "iframe",
    "input",
    "link",
    "map",
    "meta",
    "noscript",
    "object",
    "optgroup",
    "option",
    "rp",
    "rt",
    "script",
    "select",
    "source",
    "style",
    "template",
    "textarea",
    "title",
    "track",
    "video",
}

_NATIVE_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/pjpeg",
    "image/gif",
    "image/bmp",
    "image/x-ms-bmp",
    "image/tiff",
    "image/tif",
    "image/x-wmf",
    "image/x-emf",
    "image/wmf",
    "image/emf",
}
_NATIVE_IMAGE_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".jpe",
    ".jfif",
    ".gif",
    ".bmp",
    ".dib",
    ".tif",
    ".tiff",
    ".wmf",
    ".emf",
}

_LINK_SCHEMES = {"http", "https", "mailto", "tel", "ftp", "file"}

_LINK_COLOR = "0563C1"
_CODE_BACKGROUND = "F2F2F2"
_PRE_BACKGROUND = "F6F8FA"
_HEADER_BACKGROUND = "F2F2F2"

# Element ordering in w:pPr, used when inserting our own children.
_PPR_AFTER_NUMPR = (
    "w:suppressLineNumbers",
    "w:pBdr",
    "w:shd",
    "w:tabs",
    "w:suppressAutoHyphens",
    "w:kinsoku",
    "w:wordWrap",
    "w:overflowPunct",
    "w:topLinePunct",
    "w:autoSpaceDE",
    "w:autoSpaceDN",
    "w:bidi",
    "w:adjustRightInd",
    "w:snapToGrid",
    "w:spacing",
    "w:ind",
    "w:contextualSpacing",
    "w:mirrorIndents",
    "w:suppressOverlap",
    "w:jc",
    "w:textDirection",
    "w:textAlignment",
    "w:textboxTightWrap",
    "w:outlineLvl",
    "w:divId",
    "w:cnfStyle",
    "w:rPr",
    "w:sectPr",
    "w:pPrChange",
)
_PPR_AFTER_BORDER = (
    "w:shd",
    "w:tabs",
    "w:suppressAutoHyphens",
    "w:kinsoku",
    "w:wordWrap",
    "w:overflowPunct",
    "w:topLinePunct",
    "w:autoSpaceDE",
    "w:autoSpaceDN",
    "w:bidi",
    "w:adjustRightInd",
    "w:snapToGrid",
    "w:spacing",
    "w:ind",
    "w:contextualSpacing",
    "w:mirrorIndents",
    "w:suppressOverlap",
    "w:jc",
    "w:textDirection",
    "w:textAlignment",
    "w:textboxTightWrap",
    "w:outlineLvl",
    "w:divId",
    "w:cnfStyle",
    "w:rPr",
    "w:sectPr",
    "w:pPrChange",
)
_PPR_AFTER_SHADING = _PPR_AFTER_BORDER[1:]


# ---------------------------------------------------------------------------
# MHTML parsing (same archive model as mhtml_to_pdf.py)
# ---------------------------------------------------------------------------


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
    keys: set[str] = field(default_factory=set)


@dataclass
class Archive:
    base_url: str
    root: Part
    parts: list[Part]
    html_parts: list[Part]


def _decode_bytes(data: bytes, charset: str | None) -> str:
    charset = charset or "utf-8"
    try:
        text = data.decode(charset)
    except (LookupError, UnicodeDecodeError):
        text = data.decode("utf-8", errors="replace")
    return text.lstrip("\ufeff")


def _sniff_charset(data: bytes, is_css: bool) -> str:
    if is_css:
        match = re.search(
            rb"(?is)^\s*@charset\s+[\"']([^\"']+)[\"']", data[:8192]
        )
    else:
        match = re.search(
            rb"(?is)<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9._:-]+)", data[:8192]
        )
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
    value = str(value).strip()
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
                payload = raw.encode(
                    mime_part.get_content_charset() or "utf-8", "replace"
                )
            else:
                payload = b""
        elif isinstance(payload, str):
            payload = payload.encode(
                mime_part.get_content_charset() or "utf-8", "replace"
            )
        elif not isinstance(payload, bytes):
            payload = bytes(payload)

        content_location = mime_part.get("Content-Location")
        content_id = mime_part.get("Content-ID")
        part = Part(
            index=index,
            content_type=content_type,
            data=payload,
            charset=mime_part.get_content_charset(),
            content_location=(
                str(content_location).strip() if content_location else None
            ),
            content_id=str(content_id).strip() if content_id else None,
            is_html=content_type
            in ("text/html", "application/xhtml+xml", "text/xhtml"),
            is_css=content_type == "text/css",
        )
        keys = set(_url_keys(part.content_location, archive_base))
        if part.content_id:
            content_id = part.content_id.strip().strip("<>").strip('"')
            keys.update({content_id, f"cid:{content_id}", f"<{content_id}>"})
        part.keys = keys
        parts.append(part)

    if not parts:
        raise ValueError("No MIME parts found in the MHTML file.")
    html_parts = [part for part in parts if part.is_html]
    if not html_parts:
        raise ValueError("The MHTML file does not contain an HTML part.")

    root = html_parts[0]
    if snapshot_url:
        wanted = _url_keys(snapshot_url, archive_base)
        for part in html_parts:
            if part.keys & wanted:
                root = part
                break

    return Archive(
        base_url=archive_base, root=root, parts=parts, html_parts=html_parts
    )


# ---------------------------------------------------------------------------
# CSS helpers
# ---------------------------------------------------------------------------


def _strip_css_comments(css: str) -> str:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    # Old-style HTML comment wrappers around <style> contents.
    return css.replace("<!--", "").replace("-->", "")


def _split_top_level(text: str, delimiter: str) -> list[str]:
    """Split on delimiter outside quotes and (), [] nesting."""
    parts: list[str] = []
    start = 0
    depth = 0
    quote: str | None = None
    i = 0
    while i < len(text):
        ch = text[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif ch == delimiter and depth == 0:
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return parts


def _parse_declarations(text: str) -> dict[str, str]:
    declarations: dict[str, str] = {}
    for item in _split_top_level(text, ";"):
        if ":" not in item:
            continue
        prop, value = item.split(":", 1)
        prop = prop.strip().lower()
        value = re.sub(r"!\s*important\s*$", "", value.strip(), flags=re.IGNORECASE)
        if not prop or prop.startswith("--") or not value:
            continue
        declarations[prop] = value.strip()
    return declarations


def _scan_css_until(css: str, start: int, stop_chars: str) -> int:
    quote: str | None = None
    depth = 0
    i = start
    while i < len(css):
        ch = css[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif depth == 0 and ch in stop_chars:
            return i
        i += 1
    return -1


def _find_matching_brace(css: str, open_index: int) -> int:
    depth = 0
    quote: str | None = None
    i = open_index
    while i < len(css):
        ch = css[i]
        if quote is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


@dataclass(frozen=True)
class CssRule:
    tag: str | None
    element_id: str | None
    classes: tuple[str, ...]
    specificity: tuple[int, int, int]
    order: int
    declarations: dict[str, str]


def _make_css_rule(
    selector: str, order: int, declarations: dict[str, str]
) -> CssRule | None:
    selector = selector.strip()
    if not selector:
        return None
    match = re.fullmatch(r"([A-Za-z][\w-]*|\*)?((?:[.#][\w-]+)*)", selector)
    if not match:
        return None  # unsupported combinator, pseudo-class, attribute selector, ...
    tag = match.group(1)
    rest = match.group(2)
    if not tag and not rest:
        return None

    tag = tag.lower() if tag else None
    element_id: str | None = None
    classes: list[str] = []
    for prefix, name in re.findall(r"([.#])([\w-]+)", rest):
        if prefix == "#":
            if element_id is not None:
                return None  # multiple ids never match
            element_id = name
        else:
            classes.append(name)

    specificity = (
        1 if element_id else 0,
        len(classes),
        1 if tag and tag != "*" else 0,
    )
    return CssRule(
        tag=tag,
        element_id=element_id,
        classes=tuple(classes),
        specificity=specificity,
        order=order,
        declarations=declarations,
    )


def _parse_css_rules(css: str) -> list[CssRule]:
    css = _strip_css_comments(css)
    rules: list[CssRule] = []
    order = 0
    i = 0
    length = len(css)
    while i < length:
        while i < length and css[i] in " \t\r\n\f;":
            i += 1
        if i >= length:
            break
        if css[i] == "@":
            stop = _scan_css_until(css, i, "{;")
            if stop < 0:
                break
            if css[stop] == ";":
                i = stop + 1
                continue
            close = _find_matching_brace(css, stop)
            if close < 0:
                break
            i = close + 1  # @font-face, @media, @keyframes, ...
            continue

        open_brace = _scan_css_until(css, i, "{")
        if open_brace < 0:
            break
        prelude = css[i:open_brace].strip()
        close = _find_matching_brace(css, open_brace)
        if close < 0:
            break
        declarations = _parse_declarations(css[open_brace + 1 : close])
        if declarations:
            for selector in _split_top_level(prelude, ","):
                rule = _make_css_rule(selector, order, declarations)
                if rule is not None:
                    rules.append(rule)
                    order += 1
        i = close + 1
    return rules


def _css_color(value: str | None) -> str | None:
    if not value:
        return None
    v = value.strip().lower()
    if v in ("transparent", "none", "inherit", "initial", "unset", "currentcolor"):
        return None
    if v in _CSS_NAMED_COLORS:
        return _CSS_NAMED_COLORS[v]
    if v.startswith("#"):
        hex_part = v[1:]
        if re.fullmatch(r"[0-9a-f]{3}", hex_part):
            return "".join(ch * 2 for ch in hex_part).upper()
        if re.fullmatch(r"[0-9a-f]{6}", hex_part):
            return hex_part.upper()
        if re.fullmatch(r"[0-9a-f]{8}", hex_part):
            return hex_part[:6].upper()
        if re.fullmatch(r"[0-9a-f]{4}", hex_part):
            return "".join(ch * 2 for ch in hex_part[:3]).upper()
        return None
    rgb = re.fullmatch(r"rgba?\((.*)\)", v, flags=re.DOTALL)
    if rgb:
        inside = rgb.group(1).replace("/", " ")
        tokens = [tok for tok in re.split(r"[\s,]+", inside.strip()) if tok]
        if len(tokens) >= 3:
            channels: list[int] = []
            for token in tokens[:3]:
                try:
                    if token.endswith("%"):
                        channels.append(
                            max(
                                0,
                                min(
                                    255,
                                    int(float(token[:-1]) * 255 / 100 + 0.5),
                                ),
                            )
                        )
                    else:
                        channels.append(max(0, min(255, round(float(token)))))
                except ValueError:
                    return None
            if len(tokens) >= 4:
                try:
                    alpha = float(tokens[3].rstrip("%"))
                    if tokens[3].endswith("%"):
                        alpha /= 100.0
                    if alpha <= 0:
                        return None
                except ValueError:
                    pass
            return "".join(f"{channel:02X}" for channel in channels)
    return None


def _css_background(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.strip().lower()
    if v in ("transparent", "none"):
        return None
    return _css_color(value)


def _css_length_emu(
    value: str | None, *, default_unit: str = "px", em_pt: float = 11.0
) -> int | None:
    if value is None:
        return None
    v = str(value).strip().lower()
    if not v or v in ("auto", "none", "normal", "inherit", "initial"):
        return None
    match = _CSS_LENGTH_RE.fullmatch(v)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2) or default_unit
    if number <= 0:
        return None
    factors = {
        "px": 9525,
        "pt": 12700,
        "pc": 152400,
        "in": 914400,
        "cm": 360000,
        "mm": 36000,
        "em": em_pt * 12700,
        "rem": 11.0 * 12700,
    }
    factor = factors.get(unit)
    if factor is None:
        return None
    return max(1, int(number * factor))


def _image_dimension_emu(
    value: str | None,
    *,
    em_pt: float,
    base_width_emu: int,
    allow_percent: bool,
) -> int | None:
    if value is None:
        return None
    v = str(value).strip().lower()
    match = _CSS_LENGTH_RE.fullmatch(v)
    if match and match.group(2) == "%":
        if not allow_percent:
            return None
        try:
            percent = float(match.group(1))
        except ValueError:
            return None
        if percent <= 0:
            return None
        return max(1, int(base_width_emu * percent / 100.0))
    return _css_length_emu(value, em_pt=em_pt)


def _tag_attr_value(tag_text: str, name: str) -> str | None:
    match = re.search(
        rf"(?<![\w:-]){re.escape(name)}\s*=\s*"
        r"(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))",
        tag_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    return next((group for group in match.groups() if group is not None), None)


def _svg_length_px(value: str | None) -> float | None:
    if value is None:
        return None
    v = str(value).strip().lower()
    if not v or v.endswith("%"):
        return None
    match = _CSS_LENGTH_RE.fullmatch(v)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2) or "px"
    factors = {
        "px": 1.0,
        "pt": 96.0 / 72.0,
        "pc": 16.0,
        "in": 96.0,
        "cm": 96.0 / 2.54,
        "mm": 96.0 / 25.4,
    }
    factor = factors.get(unit)
    if factor is None or number <= 0:
        return None
    return number * factor


def _svg_metrics(
    svg_bytes: bytes,
) -> tuple[float | None, float | None, float | None, float | None]:
    """Return (width_px, height_px, viewBox width, viewBox height)."""
    text = svg_bytes[:65536].decode("utf-8", errors="replace")
    match = _SVG_OPEN_TAG_RE.search(text)
    if not match:
        return None, None, None, None
    tag_text = match.group(0)
    width = _svg_length_px(_tag_attr_value(tag_text, "width"))
    height = _svg_length_px(_tag_attr_value(tag_text, "height"))
    viewbox_width = viewbox_height = None
    viewbox = _tag_attr_value(tag_text, "viewbox")
    if viewbox:
        parts = [part for part in re.split(r"[\s,]+", viewbox.strip()) if part]
        if len(parts) == 4:
            try:
                vb_width = float(parts[2])
                vb_height = float(parts[3])
            except ValueError:
                vb_width = vb_height = 0.0
            if vb_width > 0 and vb_height > 0:
                viewbox_width, viewbox_height = vb_width, vb_height
    return width, height, viewbox_width, viewbox_height


def _svg_logical_px(svg_bytes: bytes) -> tuple[float, float]:
    """Intrinsic CSS-pixel size of an SVG, following browser defaults."""
    width, height, viewbox_width, viewbox_height = _svg_metrics(svg_bytes)
    if width and height:
        return width, height
    if viewbox_width and viewbox_height:
        if width:
            return width, width * viewbox_height / viewbox_width
        if height:
            return height * viewbox_width / viewbox_height, height
        return viewbox_width, viewbox_height
    if width:
        return width, 150.0
    if height:
        return 300.0, height
    return 300.0, 150.0


def _srcset_urls(value: str | None) -> list[str]:
    if not value:
        return []
    text = str(value).strip()
    if not text or "data:" in text:
        return []
    urls: list[str] = []
    for candidate in text.split(","):
        pieces = candidate.strip().split()
        if pieces:
            urls.append(pieces[0])
    return urls


def _css_font_size_pt(value: str | None, parent_pt: float | None) -> float | None:
    if not value:
        return None
    v = value.strip().lower()
    if v in _FONT_SIZE_KEYWORDS:
        return _FONT_SIZE_KEYWORDS[v]
    if v in ("inherit", "initial", "unset", "smaller", "larger"):
        return None
    match = _CSS_LENGTH_RE.fullmatch(v)
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2) or "px"
    if number <= 0:
        return None
    base = parent_pt if parent_pt is not None else 11.0
    if unit == "px":
        size = number * 0.75
    elif unit == "pt":
        size = number
    elif unit == "pc":
        size = number * 12.0
    elif unit == "in":
        size = number * 72.0
    elif unit == "cm":
        size = number * 72.0 / 2.54
    elif unit == "mm":
        size = number * 72.0 / 25.4
    elif unit == "em":
        size = number * base
    elif unit == "rem":
        size = number * 11.0
    elif unit == "%":
        size = number * base / 100.0
    else:
        return None
    return max(4.0, min(96.0, size))


def _alignment_value(value: str | None) -> str | None:
    if not value:
        return None
    key = value.strip().lower().split()[0]
    if key in ("left", "right", "center", "justify", "start", "end"):
        return key
    return None


def _media_applies(media: Any) -> bool:
    if not media:
        return True
    if isinstance(media, (list, tuple)):
        media = " ".join(map(str, media))
    tokens = [tok for tok in re.split(r"[\s,]+", str(media).lower()) if tok]
    return any(tok in ("all", "screen") for tok in tokens)


# ---------------------------------------------------------------------------
# Document model helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InlineStyle:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    superscript: bool = False
    subscript: bool = False
    color: str | None = None
    background: str | None = None
    font_size_pt: float | None = None
    monospace: bool = False


@dataclass(frozen=True)
class RenderContext:
    inline: InlineStyle
    alignment: str | None = None
    indent_emu: int = 0
    list_level: int = 0


@dataclass
class ListMarkerHook:
    num_id: int | None
    level: int
    pending: bool = True
    indent_emu: int = 0


@dataclass
class FlowScope:
    container: Any
    hook: ListMarkerHook | None = None
    current: Any = None


def _set_rfonts(
    r_fonts: Any,
    latin: str = _DEFAULT_LATIN_FONT,
    east_asia: str = _DEFAULT_CJK_FONT,
) -> None:
    """Set explicit fonts on a w:rFonts element, removing theme references."""
    for attr in _THEME_FONT_ATTRS:
        key = qn(attr)
        if key in r_fonts.attrib:
            del r_fonts.attrib[key]
    r_fonts.set(qn("w:ascii"), latin)
    r_fonts.set(qn("w:hAnsi"), latin)
    r_fonts.set(qn("w:eastAsia"), east_asia)
    r_fonts.set(qn("w:cs"), latin)


def _paragraph_has_content(p_el: Any) -> bool:
    for node in p_el.iter():
        if node.tag == qn("w:t") and (node.text or ""):
            return True
        if node.tag in (
            qn("w:drawing"),
            qn("w:br"),
            qn("w:tab"),
            qn("w:pict"),
            qn("w:object"),
        ):
            return True
    return False


def _shade_run(run: Any, fill: str) -> None:
    r_pr = run._r.get_or_add_rPr()
    for old in r_pr.findall(qn("w:shd")):
        r_pr.remove(old)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    r_pr.insert_element_before(
        shd,
        "w:fitText",
        "w:vertAlign",
        "w:rtl",
        "w:cs",
        "w:em",
        "w:lang",
        "w:eastAsianLayout",
        "w:specVanish",
        "w:oMath",
    )


def _shade_paragraph(paragraph: Any, fill: str) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:shd")):
        p_pr.remove(old)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    p_pr.insert_element_before(shd, *_PPR_AFTER_SHADING)


def _shade_cell(cell: Any, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    for old in tc_pr.findall(qn("w:shd")):
        tc_pr.remove(old)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    tc_pr.insert_element_before(
        shd,
        "w:noWrap",
        "w:tcMar",
        "w:textDirection",
        "w:tcFitText",
        "w:vAlign",
        "w:hideMark",
        "w:headers",
        "w:cellIns",
        "w:cellDel",
        "w:cellMerge",
        "w:tcPrChange",
    )


def _add_bottom_border(paragraph: Any) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:pBdr")):
        p_pr.remove(old)
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "auto")
    p_bdr.append(bottom)
    p_pr.insert_element_before(p_bdr, *_PPR_AFTER_BORDER)


def _mark_header_row(row: Any) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:tblHeader")) is not None:
        return
    header = OxmlElement("w:tblHeader")
    tr_pr.insert_element_before(
        header,
        "w:tblCellSpacing",
        "w:jc",
        "w:hidden",
        "w:ins",
        "w:del",
        "w:trPrChange",
    )


def _apply_numbering(paragraph: Any, num_id: int, level: int) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    for old in p_pr.findall(qn("w:numPr")):
        p_pr.remove(old)
    num_pr = OxmlElement("w:numPr")
    ilvl = OxmlElement("w:ilvl")
    ilvl.set(qn("w:val"), str(level))
    num_id_el = OxmlElement("w:numId")
    num_id_el.set(qn("w:val"), str(num_id))
    num_pr.append(ilvl)
    num_pr.append(num_id_el)
    p_pr.insert_element_before(num_pr, *_PPR_AFTER_NUMPR)


def _parse_span(value: str | None, default: int, limit: int) -> int:
    if value is None:
        return default
    v = str(value).strip()
    if not v:
        return default
    try:
        number = int(float(v))
    except ValueError:
        return default
    if number <= 0:
        return default
    return max(1, min(number, limit))


# ---------------------------------------------------------------------------
# MHTML -> DOCX renderer
# ---------------------------------------------------------------------------


class DocxRenderer:
    def __init__(
        self,
        archive: Archive,
        page_size: str,
        landscape: bool,
        fetch_images: bool = True,
    ):
        self.archive = archive
        self.page_size = page_size
        self.landscape = landscape
        self.fetch_images = fetch_images
        self.doc = Document()
        self.base_url = archive.base_url
        self.title = ""
        self.warnings: list[str] = []
        self._warning_set: set[str] = set()
        self._remote_cache: dict[str, tuple[bytes | None, str, str, str | None]] = {}

        self._decl_cache: dict[int, dict[str, str]] = {}
        self._css_rules: list[CssRule] = []
        self._css_by_tag: dict[str, list[CssRule]] = defaultdict(list)
        self._css_by_class: dict[str, list[CssRule]] = defaultdict(list)
        self._css_by_id: dict[str, list[CssRule]] = defaultdict(list)
        self._css_any: list[CssRule] = []

        self._resource_lookup: dict[str, Part] = {}
        self._resource_basename: dict[str, list[Part]] = defaultdict(list)
        for part in archive.parts:
            if part.is_html:
                continue
            for key in part.keys:
                self._resource_lookup.setdefault(key, part)
            basename = _basename(part.content_location)
            if basename:
                self._resource_basename[basename.lower()].append(part)
                self._resource_basename[basename].append(part)

        self._numbering: Any = None
        self._next_num_id = 1
        self._next_abstract_id = 0
        self._abstract_ids: dict[tuple[str, int], int] = {}
        self._setup_default_fonts()
        self._setup_numbering()
        self._setup_page()
        self._max_width_emu = self._content_width_emu

    # -- document setup ---------------------------------------------------

    def warn(self, message: str) -> None:
        if message not in self._warning_set:
            self._warning_set.add(message)
            self.warnings.append(message)

    def _setup_page(self) -> None:
        section = self.doc.sections[0]
        if self.page_size == "Letter":
            width, height = Inches(8.5), Inches(11)
        elif self.page_size == "Legal":
            width, height = Inches(8.5), Inches(14)
        else:
            width, height = Cm(21.0), Cm(29.7)
        if self.landscape:
            width, height = height, width
        section.page_width = width
        section.page_height = height
        section.top_margin = Cm(2.0)
        section.bottom_margin = Cm(2.0)
        section.left_margin = Cm(2.0)
        section.right_margin = Cm(2.0)
        self._content_width_emu = int(width - section.left_margin - section.right_margin)

    def _setup_default_fonts(self) -> None:
        """Make 宋体 / Times New Roman the document-wide defaults."""
        styles_el = self.doc.styles.element
        doc_defaults = styles_el.find(qn("w:docDefaults"))
        if doc_defaults is not None:
            for r_fonts in doc_defaults.iter(qn("w:rFonts")):
                _set_rfonts(r_fonts)

        try:
            normal = self.doc.styles["Normal"]
            normal_fonts = normal.element.get_or_add_rPr().get_or_add_rFonts()
            _set_rfonts(normal_fonts)
        except Exception:
            pass

        # Built-in Heading/Title/etc. styles reference theme fonts; replace
        # those references so Word never falls back to Calibri/Cambria.
        for r_fonts in styles_el.iter(qn("w:rFonts")):
            if any(qn(attr) in r_fonts.attrib for attr in _THEME_FONT_ATTRS):
                _set_rfonts(r_fonts)

    def _setup_numbering(self) -> None:
        try:
            numbering = self.doc.part.numbering_part.element
        except Exception:
            return
        nums = numbering.findall(qn("w:num"))
        max_num_id = 0
        for num in nums:
            try:
                max_num_id = max(max_num_id, int(num.get(qn("w:numId"), "0")))
            except ValueError:
                pass
        self._numbering = numbering
        self._next_num_id = max_num_id + 1

        max_abstract_id = -1
        for abstract in numbering.findall(qn("w:abstractNum")):
            try:
                max_abstract_id = max(
                    max_abstract_id, int(abstract.get(qn("w:abstractNumId"), "-1"))
                )
            except ValueError:
                pass
        self._next_abstract_id = max_abstract_id + 1

    def _abstract_id_for(self, kind: str, level: int) -> int:
        """Create a single-level abstractNum for this kind and nesting depth.

        Each depth gets its own definition so a fresh w:num can restart the
        numbering and still use ilvl=0, which works consistently in Word.
        """
        level = max(0, min(level, 15))
        key = (kind, level)
        existing = self._abstract_ids.get(key)
        if existing is not None:
            return existing
        abstract_id = self._next_abstract_id
        self._next_abstract_id += 1
        self._abstract_ids[key] = abstract_id

        abstract = OxmlElement("w:abstractNum")
        abstract.set(qn("w:abstractNumId"), str(abstract_id))
        multi = OxmlElement("w:multiLevelType")
        multi.set(qn("w:val"), "singleLevel")
        abstract.append(multi)

        lvl = OxmlElement("w:lvl")
        lvl.set(qn("w:ilvl"), "0")
        start_el = OxmlElement("w:start")
        start_el.set(qn("w:val"), "1")
        lvl.append(start_el)
        num_fmt = OxmlElement("w:numFmt")
        num_fmt.set(qn("w:val"), "decimal" if kind == "numbered" else "bullet")
        lvl.append(num_fmt)
        lvl_text = OxmlElement("w:lvlText")
        if kind == "numbered":
            lvl_text.set(qn("w:val"), "%1.")
        else:
            lvl_text.set(qn("w:val"), ("\u2022", "\u25cb", "\u25aa")[level % 3])
        lvl.append(lvl_text)
        lvl_jc = OxmlElement("w:lvlJc")
        lvl_jc.set(qn("w:val"), "left")
        lvl.append(lvl_jc)

        p_pr = OxmlElement("w:pPr")
        ind = OxmlElement("w:ind")
        ind.set(qn("w:left"), str(360 * (level + 1)))
        ind.set(qn("w:hanging"), "360")
        p_pr.append(ind)
        lvl.append(p_pr)

        if kind != "numbered":
            r_pr = OxmlElement("w:rPr")
            r_fonts = OxmlElement("w:rFonts")
            r_fonts.set(qn("w:ascii"), "Arial")
            r_fonts.set(qn("w:hAnsi"), "Arial")
            r_fonts.set(qn("w:hint"), "default")
            r_pr.append(r_fonts)
            lvl.append(r_pr)
        abstract.append(lvl)

        first_num = self._numbering.find(qn("w:num"))
        if first_num is not None:
            first_num.addprevious(abstract)
        else:
            cleanup = self._numbering.find(qn("w:numIdMacAtCleanup"))
            if cleanup is not None:
                cleanup.addprevious(abstract)
            else:
                self._numbering.append(abstract)
        return abstract_id

    def _new_num_id(
        self, ordered: bool, start: int = 1, level: int = 0
    ) -> int | None:
        if self._numbering is None:
            return None
        kind = "numbered" if ordered else "bullet"
        abstract_id = self._abstract_id_for(kind, level)
        num_id = self._next_num_id
        self._next_num_id += 1
        num = OxmlElement("w:num")
        num.set(qn("w:numId"), str(num_id))
        abstract_el = OxmlElement("w:abstractNumId")
        abstract_el.set(qn("w:val"), str(abstract_id))
        num.append(abstract_el)
        if ordered and start != 1:
            override = OxmlElement("w:lvlOverride")
            override.set(qn("w:ilvl"), "0")
            start_el = OxmlElement("w:startOverride")
            start_el.set(qn("w:val"), str(start))
            override.append(start_el)
            num.append(override)
        cleanup = self._numbering.find(qn("w:numIdMacAtCleanup"))
        if cleanup is not None:
            cleanup.addprevious(num)
        else:
            self._numbering.append(num)
        return num_id

    # -- resource and archive lookup -------------------------------------

    def _resolve_part(self, raw_url: str, base_url: str | None) -> Part | None:
        raw_url = str(raw_url).strip()
        if len(raw_url) >= 2 and raw_url[0] == raw_url[-1] and raw_url[0] in "\"'":
            raw_url = raw_url[1:-1].strip()
        if not raw_url:
            return None
        low = raw_url.lower()
        if low.startswith(
            ("#", "data:", "blob:", "javascript:", "mailto:", "tel:", "about:", "vbscript:")
        ):
            return None

        for key in _url_keys(raw_url, base_url):
            part = self._resource_lookup.get(key)
            if part is not None:
                return part

        parsed = urlparse(raw_url)
        is_relative = not parsed.scheme and not raw_url.startswith("//")
        is_local = parsed.scheme.lower() == "file" or bool(
            re.match(r"^[A-Za-z]:[\\/]", raw_url)
        )
        if is_relative or is_local:
            path = parsed.path or raw_url
            name = unquote(re.split(r"[\\/]", path)[-1])
            if name:
                matches = self._resource_basename.get(name) or self._resource_basename.get(
                    name.lower()
                )
                if matches:
                    unique: dict[int, Part] = {}
                    for part in matches:
                        unique[part.index] = part
                    if len(unique) == 1:
                        return next(iter(unique.values()))
        return None

    def _short_url(self, url: str, limit: int = 80) -> str:
        url = url.strip()
        if len(url) <= limit:
            return url
        return url[: limit - 3] + "..."

    def _normalize_href(self, raw: str) -> str | None:
        raw = raw.strip()
        if not raw:
            return None
        low = raw.lower()
        if low.startswith(("javascript:", "vbscript:", "data:", "blob:", "about:")):
            return None
        absolute = urljoin(self.base_url, raw)
        parsed = urlparse(absolute)
        if parsed.scheme.lower() not in _LINK_SCHEMES:
            return None
        return absolute

    def _anchor_info(self, el: Tag) -> tuple[str, str] | None:
        """Return ('external', url) for hyperlinks; internal anchors stay text."""
        if el.name != "a":
            return None
        raw = el.get("href")
        if not raw:
            return None
        raw = str(raw).strip()
        if not raw or raw.startswith("#"):
            return None
        href = self._normalize_href(raw)
        if not href:
            return None
        return ("external", href)

    def _remote_url(self, raw: str | None) -> str | None:
        raw = str(raw or "").strip()
        if not raw:
            return None
        if raw.lower().startswith(("data:", "cid:", "javascript:", "vbscript:", "blob:")):
            return None
        raw_scheme = urlparse(raw).scheme.lower()
        if raw_scheme and raw_scheme not in ("http", "https"):
            return None
        absolute = urljoin(self.base_url, raw)
        parsed = urlparse(absolute)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return urldefrag(absolute)[0]
        return None

    def _referer_header(self) -> str | None:
        parsed = urlparse(self.base_url)
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            return f"{parsed.scheme.lower()}://{parsed.netloc}/"
        return None

    def _load_embedded_image_source(
        self, src: str
    ) -> tuple[bytes | None, str, str, str | None]:
        """Resolve an image from a data URI or a MIME part in the archive."""
        src = str(src).strip()
        if not src:
            return None, "", "", None
        if src.lower().startswith("data:"):
            header, sep, data = src[5:].partition(",")
            if not sep:
                return None, "", "", "Malformed data: image URI was skipped."
            mime = header.split(";")[0].strip().lower()
            is_base64 = ";base64" in header.lower()
            try:
                if is_base64:
                    cleaned = re.sub(r"\s+", "", data)
                    cleaned += "=" * (-len(cleaned) % 4)
                    blob = base64.b64decode(cleaned, validate=False)
                else:
                    blob = unquote_to_bytes(data)
            except (binascii.Error, ValueError):
                return None, mime, "data-uri", "Malformed base64 image data was skipped."
            if not blob:
                return None, mime, "data-uri", "Empty data: image was skipped."
            return blob, mime, "data-uri", None

        part = self._resolve_part(src, self.base_url)
        if part is not None:
            name = _basename(part.content_location) or _basename(src)
            mime = (part.content_type or "").lower()
            if mime in (
                "application/octet-stream",
                "binary/octet-stream",
                "",
                "text/plain",
            ):
                guessed, _ = mimetypes.guess_type(name or src)
                if guessed:
                    mime = guessed.lower()
            return part.data, mime, name, None

        # Remote URLs are handled by the fetch stage, not reported as missing
        # embedded resources.
        if self._remote_url(src):
            return None, "", _basename(src), None
        name = _basename(src)
        label = name or self._short_url(src)
        return None, "", name, f"Image was not found in the archive: {label}"

    def _download_remote_image(
        self, url: str
    ) -> tuple[bytes | None, str, str, str | None]:
        name = _basename(url) or "remote-image"
        headers = {
            "User-Agent": _FETCH_USER_AGENT,
            "Accept": (
                "image/avif,image/webp,image/apng,image/svg+xml,"
                "image/*,*/*;q=0.8"
            ),
            "Accept-Language": "en-US,en;q=0.9,*;q=0.5",
        }
        referer = self._referer_header()
        if referer:
            headers["Referer"] = referer

        short = self._short_url(url)
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=_FETCH_TIMEOUT) as response:
                content_type = response.headers.get("Content-Type") or ""
                mime = content_type.split(";")[0].strip().lower()
                content_length = response.headers.get("Content-Length")
                if content_length:
                    try:
                        length_value = int(content_length)
                    except ValueError:
                        length_value = 0
                    if length_value > _FETCH_MAX_BYTES:
                        limit_mb = _FETCH_MAX_BYTES // (1024 * 1024)
                        return (
                            None,
                            "",
                            name,
                            f"Remote image is larger than {limit_mb} MB: {short}",
                        )
                blob = response.read(_FETCH_MAX_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return None, "", name, f"Could not fetch remote image (HTTP {exc.code}): {short}"
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                detail = "timed out"
            else:
                detail = str(reason).strip() or reason.__class__.__name__
            return None, "", name, f"Could not fetch remote image ({detail}): {short}"
        except Exception as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            return None, "", name, f"Could not fetch remote image ({detail}): {short}"

        if not blob:
            return None, "", name, f"Remote image response was empty: {short}"
        if len(blob) > _FETCH_MAX_BYTES:
            limit_mb = _FETCH_MAX_BYTES // (1024 * 1024)
            return None, "", name, f"Remote image is larger than {limit_mb} MB: {short}"

        generic_types = {
            "",
            "application/octet-stream",
            "binary/octet-stream",
            "unknown/unknown",
        }
        if mime and mime not in generic_types and not mime.startswith("image/"):
            return None, "", name, f"Remote URL returned {mime}, not an image: {short}"
        if mime in generic_types:
            guessed, _ = mimetypes.guess_type(name)
            if guessed:
                mime = guessed.lower()
        return blob, mime, name, None

    def _fetch_remote_image(
        self, url: str
    ) -> tuple[bytes | None, str, str, str | None]:
        if url in self._remote_cache:
            return self._remote_cache[url]
        result = self._download_remote_image(url)
        self._remote_cache[url] = result
        return result

    def _is_svg_source(self, blob: bytes, mime: str, name: str) -> bool:
        mime = (mime or "").lower().split(";")[0].strip()
        ext = Path(name).suffix.lower() if name and name != "data-uri" else ""
        if mime == "image/svg+xml" or ext == ".svg":
            return True
        if mime in ("", "application/octet-stream", "binary/octet-stream", "text/plain"):
            head = blob[:2048].lstrip().lower()
            if b"<svg" in head:
                return True
        return False

    def _serialize_inline_svg(self, svg_el: Tag) -> bytes:
        clone = copy.copy(svg_el)
        nodes: list[Tag] = [clone] + list(clone.find_all(True))
        has_xlink = False
        for node in nodes:
            node_name = str(node.name or "")
            mapped_name = _SVG_TAG_NAMES.get(node_name.lower(), node_name)
            if mapped_name != node.name:
                node.name = mapped_name
            attrs: dict[str, Any] = {}
            raw_attrs = node.attrs.items() if isinstance(node.attrs, dict) else node.attrs
            for key, value in raw_attrs:
                key_text = str(key)
                if value is None:
                    value = ""
                elif isinstance(value, (list, tuple)):
                    value = " ".join(str(item) for item in value)
                mapped_key = _SVG_ATTR_NAMES.get(key_text.lower(), key_text)
                if mapped_key.lower().startswith("xlink:"):
                    has_xlink = True
                attrs[mapped_key] = value
            node.attrs = attrs

        root_attrs = clone.attrs
        if not any(str(key).lower() == "xmlns" for key in root_attrs):
            root_attrs["xmlns"] = "http://www.w3.org/2000/svg"
        if has_xlink and not any(str(key).lower() == "xmlns:xlink" for key in root_attrs):
            root_attrs["xmlns:xlink"] = "http://www.w3.org/1999/xlink"
        return str(clone).encode("utf-8")

    def _resolve_display_size(
        self,
        width_raw: str | None,
        height_raw: str | None,
        em_pt: float,
        native_w_px: float | None,
        native_h_px: float | None,
    ) -> tuple[int | None, int | None]:
        width = _image_dimension_emu(
            width_raw,
            em_pt=em_pt,
            base_width_emu=self._max_width_emu,
            allow_percent=True,
        )
        height = _image_dimension_emu(
            height_raw,
            em_pt=em_pt,
            base_width_emu=self._max_width_emu,
            allow_percent=False,
        )
        native_width = (
            int(round(native_w_px * 9525))
            if native_w_px and native_w_px > 0
            else None
        )
        native_height = (
            int(round(native_h_px * 9525))
            if native_h_px and native_h_px > 0
            else None
        )
        if native_width and native_height:
            if width and not height:
                height = max(1, int(width * native_height / native_width))
            elif height and not width:
                width = max(1, int(height * native_width / native_height))
            elif not width and not height:
                width, height = native_width, native_height

        max_width = max(1, self._max_width_emu)
        if width and width > max_width:
            scale = max_width / width
            width = max_width
            if height:
                height = max(1, int(height * scale))
        return width, height

    def _rasterize_svg(
        self, svg_bytes: bytes, width: int | None, height: int | None, label: str
    ) -> tuple[bytes | None, str | None]:
        if cairosvg is None:
            return (
                None,
                "SVG rendering requires CairoSVG. "
                "Install it with: pip install cairosvg",
            )
        if not width or not height:
            return None, f"SVG {label} has no usable dimensions."
        out_w = max(1, round(width / 9525 * _SVG_RASTER_SCALE))
        out_h = max(1, round(height / 9525 * _SVG_RASTER_SCALE))
        max_dim = max(out_w, out_h)
        if max_dim > _SVG_MAX_RASTER_PX:
            factor = _SVG_MAX_RASTER_PX / max_dim
            out_w = max(1, round(out_w * factor))
            out_h = max(1, round(out_h * factor))
        try:
            png = cairosvg.svg2png(
                bytestring=svg_bytes,
                output_width=out_w,
                output_height=out_h,
                unsafe=False,
            )
        except Exception as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            return None, f"Could not render SVG {label}: {detail}"
        if not png:
            return None, f"SVG {label} rendered an empty image."
        return bytes(png), None

    def _embed_svg_image(
        self,
        svg_bytes: bytes,
        paragraph: Any,
        style: InlineStyle,
        width_raw: str | None,
        height_raw: str | None,
        *,
        em_pt: float,
        alt: str,
        name: str,
        target: Any | None,
        label: str,
        inline: bool,
    ) -> bool:
        native_w_px, native_h_px = _svg_logical_px(svg_bytes)
        width, height = self._resolve_display_size(
            width_raw, height_raw, em_pt, native_w_px, native_h_px
        )
        png, problem = self._rasterize_svg(svg_bytes, width, height, label)
        if png is None:
            if problem:
                self.warn(problem)
            if alt or not inline:
                self._append_image_fallback(paragraph, alt, name, style, target)
            return False
        embed_label = name if name and name != "data-uri" else label
        return self._place_image(
            paragraph,
            png,
            width,
            height,
            alt=alt,
            name=name,
            style=style,
            target=target,
            label=embed_label,
            mime="image/png",
        )

    def _prepare_image(self, blob: bytes, mime: str, name: str) -> bytes | None:
        mime = (mime or "").lower().split(";")[0].strip()
        ext = Path(name).suffix.lower() if name and name != "data-uri" else ""

        mime_is_generic = mime in ("", "application/octet-stream", "binary/octet-stream")
        if not mime_is_generic and mime in _NATIVE_IMAGE_MIMES:
            return blob
        if mime_is_generic and ext in _NATIVE_IMAGE_EXTS:
            return blob

        if PILImage is None:
            # Let python-docx try; if it cannot handle the format it will warn.
            return blob
        try:
            with PILImage.open(io.BytesIO(blob)) as image:
                image.seek(0)
                has_alpha = image.mode in ("RGBA", "LA", "PA") or (
                    image.mode == "P" and "transparency" in image.info
                )
                if image.mode == "CMYK":
                    converted = image.convert("RGB")
                elif has_alpha:
                    converted = image.convert("RGBA")
                else:
                    converted = image.convert("RGB")
                out = io.BytesIO()
                converted.save(out, format="PNG")
                return out.getvalue()
        except Exception as exc:
            label = name or mime or "image"
            self.warn(f"Could not convert image '{label}': {exc}")
            return None

    # -- CSS and declaration matching ------------------------------------

    def _build_css(self, css_text: str) -> None:
        rules = _parse_css_rules(css_text)
        self._css_rules = rules
        for rule in rules:
            if rule.tag == "*":
                self._css_any.append(rule)
            elif rule.tag:
                self._css_by_tag[rule.tag].append(rule)
            for class_name in rule.classes:
                self._css_by_class[class_name].append(rule)
            if rule.element_id:
                self._css_by_id[rule.element_id].append(rule)

    def _matched_rules(self, el: Tag) -> list[CssRule]:
        candidates: set[int] = {rule.order for rule in self._css_any}
        candidates.update(rule.order for rule in self._css_by_tag.get(el.name, ()))
        classes = el.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        for class_name in classes:
            candidates.update(
                rule.order for rule in self._css_by_class.get(str(class_name), ())
            )
        element_id = el.get("id")
        if element_id:
            candidates.update(
                rule.order for rule in self._css_by_id.get(str(element_id), ())
            )

        matched: list[CssRule] = []
        class_set = {str(name) for name in classes}
        for order in candidates:
            rule = self._css_rules[order]
            if rule.tag not in (None, "*") and rule.tag != el.name:
                continue
            if rule.element_id is not None and rule.element_id != element_id:
                continue
            if rule.classes and not all(name in class_set for name in rule.classes):
                continue
            matched.append(rule)
        matched.sort(key=lambda rule: (rule.specificity, rule.order))
        return matched

    def _declarations_for(self, el: Tag) -> dict[str, str]:
        cache_key = id(el)
        cached = self._decl_cache.get(cache_key)
        if cached is not None:
            return cached

        declarations: dict[str, str] = {}
        tag = el.name

        # Presentational HTML attributes sit below author CSS in the cascade.
        if tag == "font":
            if el.get("color"):
                declarations["color"] = str(el.get("color"))
            if el.get("face"):
                declarations["font-family"] = str(el.get("face"))
            size = el.get("size")
            if size:
                try:
                    px = _HTML_FONT_SIZES.get(int(str(size).strip()))
                except ValueError:
                    px = None
                if px:
                    declarations["font-size"] = f"{px}px"
        if tag != "table":
            align = str(el.get("align") or "").strip().lower()
            if align in ("left", "right", "center", "justify"):
                declarations["text-align"] = align
        if tag in ("body", "table", "tr", "td", "th") and el.get("bgcolor"):
            declarations["background-color"] = str(el.get("bgcolor"))

        for rule in self._matched_rules(el):
            declarations.update(rule.declarations)

        style_attr = el.get("style")
        if style_attr:
            declarations.update(_parse_declarations(str(style_attr)))

        self._decl_cache[cache_key] = declarations
        return declarations

    def _is_hidden(self, el: Tag) -> bool:
        if el.has_attr("hidden"):
            return True
        if el.name == "dialog" and not el.has_attr("open"):
            return True
        declarations = self._declarations_for(el)
        if declarations.get("display", "").strip().lower() == "none":
            return True
        if declarations.get("visibility", "").strip().lower() in ("hidden", "collapse"):
            return True
        return False

    def _derive_inline_style(
        self, base: InlineStyle, el: Tag, declarations: dict[str, str] | None = None
    ) -> InlineStyle:
        if declarations is None:
            declarations = self._declarations_for(el)
        tag = el.name
        style = base

        # Tag defaults first, so author CSS and inline styles can override them.
        if tag in ("b", "strong", "th"):
            style = replace(style, bold=True)
        if tag in ("i", "em", "cite", "dfn", "var"):
            style = replace(style, italic=True)
        if tag in ("u", "ins"):
            style = replace(style, underline=True)
        if tag in ("s", "strike", "del"):
            style = replace(style, strike=True)
        if tag == "sup":
            style = replace(style, superscript=True, subscript=False)
        elif tag == "sub":
            style = replace(style, subscript=True, superscript=False)
        elif tag == "mark":
            style = replace(style, background=style.background or "FFFF00")
        elif tag in ("small", "big"):
            factor = 0.85 if tag == "small" else 1.2
            base_size = style.font_size_pt if style.font_size_pt is not None else 11.0
            style = replace(style, font_size_pt=max(4.0, min(96.0, base_size * factor)))
        elif tag == "a" and self._anchor_info(el) is not None:
            style = replace(style, underline=True, color=_LINK_COLOR)
        elif tag in ("code", "kbd", "samp", "tt"):
            style = replace(
                style,
                monospace=True,
                font_size_pt=style.font_size_pt if style.font_size_pt is not None else 10.0,
                background=style.background or _CODE_BACKGROUND,
            )
        elif tag == "pre":
            style = replace(
                style,
                monospace=True,
                font_size_pt=style.font_size_pt if style.font_size_pt is not None else 9.5,
            )

        # CSS declarations (already cascaded with inline style on top).
        color_value = declarations.get("color")
        if color_value is not None:
            color = _css_color(color_value)
            if color:
                style = replace(style, color=color)

        background_value = declarations.get("background-color")
        if background_value is not None:
            low_bg = background_value.strip().lower()
            if low_bg in ("transparent", "none"):
                style = replace(style, background=None)
            else:
                background = _css_color(background_value)
                if background:
                    style = replace(style, background=background)

        weight_value = declarations.get("font-weight")
        if weight_value is not None:
            weight = weight_value.strip().lower()
            if weight in ("bold", "bolder"):
                style = replace(style, bold=True)
            elif weight in ("normal", "lighter"):
                style = replace(style, bold=False)
            else:
                try:
                    style = replace(style, bold=float(weight) >= 600)
                except ValueError:
                    pass

        font_style_value = declarations.get("font-style")
        if font_style_value is not None:
            font_style = font_style_value.strip().lower()
            if font_style in ("italic", "oblique"):
                style = replace(style, italic=True)
            elif font_style == "normal":
                style = replace(style, italic=False)

        decoration = declarations.get("text-decoration")
        if decoration is None:
            decoration = declarations.get("text-decoration-line")
        if decoration is not None:
            tokens = set(decoration.strip().lower().split())
            if "none" in tokens:
                style = replace(style, underline=False, strike=False)
            else:
                if "underline" in tokens:
                    style = replace(style, underline=True)
                if "line-through" in tokens:
                    style = replace(style, strike=True)

        valign = declarations.get("vertical-align")
        if valign is not None:
            v = valign.strip().lower()
            if v == "super":
                style = replace(style, superscript=True, subscript=False)
            elif v == "sub":
                style = replace(style, subscript=True, superscript=False)
            elif v == "baseline":
                style = replace(style, superscript=False, subscript=False)

        font_size_value = declarations.get("font-size")
        if font_size_value is not None:
            size = _css_font_size_pt(font_size_value, style.font_size_pt)
            if size is not None:
                style = replace(style, font_size_pt=size)

        # Web font-family declarations are intentionally ignored: the output
        # always uses 宋体 for Chinese and Times New Roman for Latin text
        # (Consolas for code/preformatted runs).
        return style

    def _context_for_block(
        self,
        el: Tag,
        ctx: RenderContext,
        *,
        extra_indent_emu: int = 0,
        force_bold: bool = False,
        force_italic: bool = False,
        forced_alignment: str | None = None,
        include_padding: bool = True,
    ) -> RenderContext:
        declarations = self._declarations_for(el)
        style = self._derive_inline_style(ctx.inline, el, declarations)
        if force_bold:
            style = replace(style, bold=True)
        if force_italic:
            style = replace(style, italic=True)

        alignment = ctx.alignment
        if forced_alignment is not None:
            alignment = forced_alignment
        declared_alignment = _alignment_value(declarations.get("text-align"))
        if declared_alignment is not None:
            alignment = declared_alignment

        indent = ctx.indent_emu + extra_indent_emu
        margin_left = _css_length_emu(
            declarations.get("margin-left"), em_pt=style.font_size_pt or 11.0
        )
        if margin_left:
            indent += margin_left
        if include_padding:
            padding_left = _css_length_emu(
                declarations.get("padding-left"), em_pt=style.font_size_pt or 11.0
            )
            if padding_left:
                indent += padding_left

        return replace(
            ctx,
            inline=style,
            alignment=alignment,
            indent_emu=indent,
        )

    # -- paragraph/run primitives ----------------------------------------

    def _new_paragraph(
        self, scope: FlowScope, ctx: RenderContext, style: str | None = None
    ) -> Any:
        hook = scope.hook
        pending_hook = hook is not None and hook.pending and hook.num_id is not None
        if style is None and pending_hook:
            style = "List Paragraph"
        paragraph = scope.container.add_paragraph(style=style)
        if ctx.alignment and ctx.alignment in _ALIGN_MAP:
            paragraph.alignment = _ALIGN_MAP[ctx.alignment]

        if pending_hook:
            _apply_numbering(paragraph, hook.num_id, hook.level)
            hook.pending = False
            paragraph.paragraph_format.space_after = Pt(2)
        elif hook is not None and hook.num_id is not None:
            # Continuation paragraphs inside a list item align with its text.
            indent = ctx.indent_emu + hook.indent_emu
            if indent > 0:
                paragraph.paragraph_format.left_indent = Emu(indent)
        elif ctx.indent_emu > 0:
            paragraph.paragraph_format.left_indent = Emu(ctx.indent_emu)

        scope.current = paragraph
        return paragraph

    def _remove_paragraph(self, paragraph: Any) -> None:
        p_el = paragraph._p
        parent = p_el.getparent()
        if parent is not None:
            parent.remove(p_el)

    def _format_run(self, run: Any, style: InlineStyle) -> None:
        if style.bold:
            run.bold = True
        if style.italic:
            run.italic = True
        if style.underline:
            run.underline = True
        if style.strike:
            run.font.strike = True
        r_fonts = run._r.get_or_add_rPr().get_or_add_rFonts()
        _set_rfonts(
            r_fonts,
            latin=_MONOSPACE_FONT if style.monospace else _DEFAULT_LATIN_FONT,
            east_asia=_DEFAULT_CJK_FONT,
        )
        if style.font_size_pt is not None:
            run.font.size = Pt(style.font_size_pt)
        if style.color:
            try:
                run.font.color.rgb = RGBColor.from_string(style.color)
            except ValueError:
                pass
        if style.background:
            _shade_run(run, style.background)
        if style.superscript:
            run.font.superscript = True
        elif style.subscript:
            run.font.subscript = True

    def _append_text(
        self,
        paragraph: Any,
        text: str,
        style: InlineStyle,
        target: Any | None = None,
    ) -> None:
        if not text:
            return
        run = paragraph.add_run(text)
        self._format_run(run, style)
        if target is not None:
            target.append(run._r)

    def _append_image_fallback(
        self,
        paragraph: Any,
        alt: str,
        name: str,
        style: InlineStyle,
        target: Any | None = None,
    ) -> None:
        if alt:
            label = alt
        elif name and name != "data-uri":
            label = f"[Image: {name}]"
        else:
            label = "[Image unavailable]"
        fallback_style = replace(
            style,
            italic=True,
            underline=False,
            background=None,
            color=style.color or "666666",
        )
        self._append_text(paragraph, label, fallback_style, target)

    def _place_image(
        self,
        paragraph: Any,
        blob: bytes,
        width: int | None,
        height: int | None,
        *,
        alt: str,
        name: str,
        style: InlineStyle,
        target: Any | None,
        label: str,
        mime: str = "",
    ) -> bool:
        run = paragraph.add_run()
        kwargs: dict[str, Any] = {}
        if width:
            kwargs["width"] = Emu(int(width))
        if height:
            kwargs["height"] = Emu(int(height))
        try:
            run.add_picture(io.BytesIO(blob), **kwargs)
            if target is not None:
                target.append(run._r)
            return True
        except Exception as exc:
            parent = run._r.getparent()
            if parent is not None:
                parent.remove(run._r)
            detail = str(exc).strip() or exc.__class__.__name__
            if PILImage is None:
                self.warn(
                    f"Could not embed image '{label}' ({detail}). "
                    "Install Pillow for extra image formats."
                )
            else:
                self.warn(f"Could not embed image '{label}': {detail}")
            self._append_image_fallback(paragraph, alt, name, style, target)
            return False

    # -- block flow -------------------------------------------------------

    def _has_block_child(self, el: Tag) -> bool:
        return any(
            isinstance(child, Tag) and child.name in _BLOCK_TAGS
            for child in el.children
        )

    def _render_flow(self, el: Tag, scope: FlowScope, ctx: RenderContext) -> None:
        for child in list(el.children):
            if isinstance(child, Tag):
                name = child.name
                if name in _SKIP_TAGS:
                    continue
                if self._is_hidden(child):
                    continue
                if name in _BLOCK_TAGS:
                    scope.current = None
                    self._render_block(child, scope, ctx)
                    scope.current = None
                elif name != "a" and self._has_block_child(child):
                    # Sites sometimes wrap whole block sequences in an inline
                    # element (e.g. Zhihu's <span class="RichText">). Treat that
                    # wrapper as a transparent block container so paragraphs,
                    # figures, headings and lists keep their structure.
                    scope.current = None
                    wrapper_ctx = self._context_for_block(child, ctx)
                    self._render_flow(child, scope, wrapper_ctx)
                    scope.current = None
                else:
                    if scope.current is None:
                        self._new_paragraph(scope, ctx)
                    self._render_inline(
                        child, scope.current, ctx.inline, ctx, scope
                    )
            elif isinstance(child, NavigableString) and not isinstance(
                child, (Comment, Doctype, ProcessingInstruction)
            ):
                text = str(child)
                if not text:
                    continue
                normalized = _ASCII_WS_RE.sub(" ", text)
                if not normalized.strip(" "):
                    if (
                        normalized
                        and scope.current is not None
                        and _paragraph_has_content(scope.current._p)
                    ):
                        self._append_text(scope.current, " ", ctx.inline)
                    continue
                if scope.current is None:
                    self._new_paragraph(scope, ctx)
                if not _paragraph_has_content(scope.current._p):
                    normalized = normalized.lstrip(" ")
                self._append_text(scope.current, normalized, ctx.inline)

    def _render_block(self, el: Tag, scope: FlowScope, ctx: RenderContext) -> None:
        tag = el.name
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = min(int(tag[1]), 9)
            self._render_paragraph(el, scope, ctx, style=f"Heading {level}")
        elif tag == "p":
            self._render_paragraph(el, scope, ctx)
        elif tag in ("ul", "ol"):
            self._render_list(el, scope, ctx)
        elif tag == "table":
            self._render_table_block(el, scope, ctx)
        elif tag == "pre":
            self._render_pre(el, scope, ctx)
        elif tag == "hr":
            self._render_hr(el, scope, ctx)
        elif tag == "blockquote":
            block_ctx = self._context_for_block(
                el, ctx, extra_indent_emu=Inches(0.35), force_italic=True
            )
            self._render_flow(el, scope, block_ctx)
        elif tag == "dt":
            self._render_paragraph(el, scope, ctx, force_bold=True)
        elif tag == "dd":
            block_ctx = self._context_for_block(
                el, ctx, extra_indent_emu=Inches(0.3)
            )
            self._render_flow(el, scope, block_ctx)
        elif tag == "center":
            block_ctx = self._context_for_block(el, ctx, forced_alignment="center")
            self._render_flow(el, scope, block_ctx)
        elif tag == "figcaption":
            block_ctx = self._context_for_block(el, ctx, force_italic=True)
            self._render_flow(el, scope, block_ctx)
        elif tag == "summary":
            block_ctx = self._context_for_block(el, ctx, force_bold=True)
            self._render_flow(el, scope, block_ctx)
        elif tag == "address":
            block_ctx = self._context_for_block(el, ctx, force_italic=True)
            self._render_flow(el, scope, block_ctx)
        elif tag == "caption":
            self._render_paragraph(
                el, scope, ctx, force_italic=True, forced_alignment="center"
            )
        else:
            block_ctx = self._context_for_block(
                el, ctx, include_padding=tag not in ("td", "th")
            )
            self._render_flow(el, scope, block_ctx)

    def _render_paragraph(
        self,
        el: Tag,
        scope: FlowScope,
        ctx: RenderContext,
        *,
        style: str | None = None,
        force_bold: bool = False,
        force_italic: bool = False,
        forced_alignment: str | None = None,
    ) -> None:
        block_ctx = self._context_for_block(
            el,
            ctx,
            force_bold=force_bold,
            force_italic=force_italic,
            forced_alignment=forced_alignment,
        )
        hook = scope.hook
        was_pending = bool(hook is not None and hook.pending)
        paragraph = self._new_paragraph(scope, block_ctx, style=style)
        self._render_inline_children(
            el, paragraph, block_ctx.inline, block_ctx, scope
        )
        if not _paragraph_has_content(paragraph._p):
            self._remove_paragraph(paragraph)
            if was_pending and hook is not None and not hook.pending:
                hook.pending = True
        scope.current = None

    def _render_pre(self, el: Tag, scope: FlowScope, ctx: RenderContext) -> None:
        block_ctx = self._context_for_block(el, ctx)
        hook = scope.hook
        was_pending = bool(hook is not None and hook.pending)
        paragraph = self._new_paragraph(scope, block_ctx)
        numbered = was_pending and hook is not None and not hook.pending
        self._render_inline_children(
            el, paragraph, block_ctx.inline, block_ctx, scope, preformatted=True
        )
        if not _paragraph_has_content(paragraph._p):
            self._remove_paragraph(paragraph)
            if was_pending and hook is not None and not hook.pending:
                hook.pending = True
            scope.current = None
            return
        paragraph.paragraph_format.space_before = Pt(4)
        paragraph.paragraph_format.space_after = Pt(6)
        if not numbered:
            paragraph.paragraph_format.left_indent = Emu(
                block_ctx.indent_emu + Inches(0.1)
            )
        _shade_paragraph(paragraph, _PRE_BACKGROUND)
        scope.current = None

    def _render_hr(self, el: Tag, scope: FlowScope, ctx: RenderContext) -> None:
        self._consume_pending_marker(scope, ctx)
        paragraph = scope.container.add_paragraph()
        paragraph.paragraph_format.space_before = Pt(6)
        paragraph.paragraph_format.space_after = Pt(6)
        _add_bottom_border(paragraph)
        scope.current = None

    def _consume_pending_marker(self, scope: FlowScope, ctx: RenderContext) -> None:
        hook = scope.hook
        if hook is not None and hook.pending and hook.num_id is not None:
            self._new_paragraph(scope, ctx)
            scope.current = None

    # -- lists ------------------------------------------------------------

    def _render_list(self, el: Tag, scope: FlowScope, ctx: RenderContext) -> None:
        self._consume_pending_marker(scope, ctx)
        list_ctx = self._context_for_block(el, ctx, include_padding=False)
        ordered = el.name == "ol"
        start = 1
        if ordered:
            try:
                start = max(0, min(1_000_000, int(float(str(el.get("start")).strip()))))
            except (TypeError, ValueError):
                start = 1
        level = max(0, min(ctx.list_level, 8))
        num_id = self._new_num_id(ordered, start, level)

        for child in list(el.children):
            if isinstance(child, Tag):
                if child.name in _SKIP_TAGS or self._is_hidden(child):
                    continue
                if child.name == "li":
                    self._render_list_item(child, num_id, level, list_ctx, scope)
                elif child.name in ("ul", "ol"):
                    nested_ctx = replace(list_ctx, list_level=level + 1)
                    self._render_list(child, scope, nested_ctx)
                else:
                    hook = ListMarkerHook(num_id=num_id, level=0)
                    item_scope = FlowScope(container=scope.container, hook=hook)
                    if child.name in _BLOCK_TAGS:
                        self._render_block(child, item_scope, list_ctx)
                    else:
                        paragraph = self._new_paragraph(item_scope, list_ctx)
                        self._render_inline(
                            child, paragraph, list_ctx.inline, list_ctx, item_scope
                        )
                    if hook.pending:
                        self._new_paragraph(item_scope, list_ctx)
                    item_scope.current = None
            elif isinstance(child, NavigableString) and not isinstance(
                child, (Comment, Doctype, ProcessingInstruction)
            ):
                text = _ASCII_WS_RE.sub(" ", str(child))
                if text.strip(" "):
                    hook = ListMarkerHook(num_id=num_id, level=0)
                    item_scope = FlowScope(container=scope.container, hook=hook)
                    paragraph = self._new_paragraph(item_scope, list_ctx)
                    self._append_text(paragraph, text.strip(" "), list_ctx.inline)
                    item_scope.current = None
        scope.current = None

    def _render_list_item(
        self,
        li: Tag,
        num_id: int | None,
        level: int,
        ctx: RenderContext,
        scope: FlowScope,
    ) -> None:
        item_base = self._context_for_block(li, ctx, include_padding=False)
        item_ctx = replace(item_base, list_level=max(0, min(level + 1, 9)))
        # Every list gets a single-level num, so paragraph-level ilvl is 0.
        # 360 twips (0.25") per depth; continuation paragraphs align to text.
        hook = ListMarkerHook(
            num_id=num_id, level=0, indent_emu=int(Inches(0.25)) * (level + 1)
        )
        item_scope = FlowScope(container=scope.container, hook=hook)
        self._render_flow(li, item_scope, item_ctx)
        if hook.pending:
            self._new_paragraph(item_scope, item_ctx)
        item_scope.current = None

    # -- tables -----------------------------------------------------------

    def _collect_table_rows(self, table_el: Tag) -> list[tuple[Tag, bool]]:
        rows: list[tuple[Tag, bool]] = []
        for child in table_el.children:
            if not isinstance(child, Tag):
                continue
            if child.name == "tr":
                rows.append((child, False))
            elif child.name in ("thead", "tbody", "tfoot"):
                for tr in child.find_all("tr", recursive=False):
                    rows.append((tr, child.name == "thead"))
        if not rows:
            for tr in table_el.find_all("tr"):
                if tr.find_parent("table") is table_el:
                    rows.append((tr, False))
        return rows

    def _clear_cell(self, cell: Any) -> None:
        tc = cell._tc
        for child in list(tc):
            if child.tag != qn("w:tcPr"):
                tc.remove(child)

    def _finalize_cell(self, cell: Any) -> None:
        tc = cell._tc
        blocks = [c for c in tc if c.tag in (qn("w:p"), qn("w:tbl"))]
        has_nonempty = any(
            c.tag == qn("w:tbl") or _paragraph_has_content(c) for c in blocks
        )
        if has_nonempty:
            for block in blocks:
                if block.tag == qn("w:p") and not _paragraph_has_content(block):
                    tc.remove(block)
        blocks = [c for c in tc if c.tag in (qn("w:p"), qn("w:tbl"))]
        if not blocks or blocks[-1].tag != qn("w:p"):
            cell.add_paragraph()

    def _render_table_block(self, el: Tag, scope: FlowScope, ctx: RenderContext) -> None:
        self._consume_pending_marker(scope, ctx)
        table_ctx = self._context_for_block(
            el, ctx, include_padding=False
        )

        caption = None
        for child in el.children:
            if isinstance(child, Tag) and child.name == "caption":
                caption = child
                break
        if caption is not None and not self._is_hidden(caption):
            self._render_paragraph(
                caption,
                scope,
                table_ctx,
                force_italic=True,
                forced_alignment="center",
            )

        rows = [
            (tr, in_thead)
            for tr, in_thead in self._collect_table_rows(el)
            if not self._is_hidden(tr)
        ]
        if not rows:
            self.warn("An empty table was skipped.")
            scope.current = None
            return

        nrows = len(rows)
        occupied: set[tuple[int, int]] = set()
        placements: list[tuple[int, int, int, int, Tag]] = []
        max_cols = 0
        for row_index, (tr, _in_thead) in enumerate(rows):
            col = 0
            for cell_el in tr.children:
                if not isinstance(cell_el, Tag) or cell_el.name not in ("td", "th"):
                    continue
                if self._is_hidden(cell_el):
                    continue
                while (row_index, col) in occupied:
                    col += 1
                raw_rowspan = str(cell_el.get("rowspan", "1")).strip()
                if raw_rowspan == "0":
                    rowspan = max(1, nrows - row_index)
                else:
                    rowspan = _parse_span(
                        cell_el.get("rowspan"), 1, max(1, nrows - row_index)
                    )
                colspan = _parse_span(cell_el.get("colspan"), 1, 64)
                placements.append((row_index, col, rowspan, colspan, cell_el))
                for rr in range(row_index, row_index + rowspan):
                    for cc in range(col, col + colspan):
                        occupied.add((rr, cc))
                max_cols = max(max_cols, col + colspan)
                col += colspan

        if not placements or max_cols <= 0:
            self.warn("An empty table was skipped.")
            scope.current = None
            return

        container = scope.container
        table = container.add_table(rows=nrows, cols=max_cols)
        try:
            table.style = "Table Grid"
        except Exception:
            pass
        table.autofit = True

        row_ctxs = [
            self._context_for_block(tr, table_ctx, include_padding=False)
            for tr, _in_thead in rows
        ]
        for row_index, (_tr, in_thead) in enumerate(rows):
            if in_thead:
                _mark_header_row(table.rows[row_index])

        for row_index, col, rowspan, colspan, cell_el in placements:
            cell = table.cell(row_index, col)
            if rowspan > 1 or colspan > 1:
                cell = cell.merge(
                    table.cell(row_index + rowspan - 1, col + colspan - 1)
                )
            self._clear_cell(cell)
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP

            cell_ctx = replace(
                self._context_for_block(
                    cell_el, row_ctxs[row_index], include_padding=False
                ),
                list_level=0,
            )
            cell_decls = self._declarations_for(cell_el)
            valign = str(
                cell_decls.get("vertical-align") or cell_el.get("valign") or ""
            ).strip().lower()
            if valign in ("middle", "center"):
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            elif valign == "bottom":
                cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.BOTTOM
            row_decls = self._declarations_for(rows[row_index][0])
            background = _css_background(cell_decls.get("background-color"))
            if background is None:
                background = _css_background(row_decls.get("background-color"))
            if background is None and cell_el.name == "th":
                background = _HEADER_BACKGROUND
            if background:
                _shade_cell(cell, background)

            previous_max_width = self._max_width_emu
            self._max_width_emu = max(
                int(Inches(0.5)),
                int(self._content_width_emu * colspan / max_cols) - 2 * 108000,
            )
            try:
                cell_scope = FlowScope(container=cell)
                self._render_flow(cell_el, cell_scope, cell_ctx)
                self._finalize_cell(cell)
            finally:
                self._max_width_emu = previous_max_width

        scope.current = None

    # -- inline content ---------------------------------------------------

    def _render_inline_children(
        self,
        el: Tag,
        paragraph: Any,
        style: InlineStyle,
        ctx: RenderContext,
        scope: FlowScope,
        target: Any | None = None,
        preformatted: bool = False,
    ) -> None:
        for child in list(el.children):
            if isinstance(child, Tag):
                self._render_inline(
                    child, paragraph, style, ctx, scope, target, preformatted
                )
            elif isinstance(child, NavigableString) and not isinstance(
                child, (Comment, Doctype, ProcessingInstruction)
            ):
                text = str(child)
                if not text:
                    continue
                if preformatted:
                    self._append_text(paragraph, text, style, target)
                    continue
                normalized = _ASCII_WS_RE.sub(" ", text)
                if not normalized.strip(" "):
                    if normalized and _paragraph_has_content(paragraph._p):
                        self._append_text(paragraph, " ", style, target)
                    continue
                if not _paragraph_has_content(paragraph._p):
                    normalized = normalized.lstrip(" ")
                self._append_text(paragraph, normalized, style, target)

    def _render_inline(
        self,
        el: Tag,
        paragraph: Any,
        base_style: InlineStyle,
        ctx: RenderContext,
        scope: FlowScope,
        target: Any | None = None,
        preformatted: bool = False,
    ) -> None:
        name = el.name
        if name in _SKIP_TAGS or self._is_hidden(el):
            return
        if name == "br":
            run = paragraph.add_run()
            run.add_break()
            if target is not None:
                target.append(run._r)
            return
        if name == "wbr":
            return
        if name == "img":
            self._render_image(el, paragraph, base_style, target)
            return
        if name == "svg":
            self._render_inline_svg(el, paragraph, base_style, target)
            return

        declarations = self._declarations_for(el)
        style = self._derive_inline_style(base_style, el, declarations)

        if name == "a" and target is None:
            anchor = self._anchor_info(el)
            if anchor is not None:
                _kind, href = anchor
                hyperlink = OxmlElement("w:hyperlink")
                hyperlink.set(qn("w:history"), "1")
                rel_id = paragraph.part.relate_to(
                    href, RT.HYPERLINK, is_external=True
                )
                hyperlink.set(qn("r:id"), rel_id)
                paragraph._p.append(hyperlink)
                self._render_inline_children(
                    el, paragraph, style, ctx, scope, hyperlink, preformatted
                )
                if len(hyperlink) == 0:
                    paragraph._p.remove(hyperlink)
                return

        # Inline element with block children (malformed HTML): keep the text
        # flow readable by separating those children with line breaks.
        has_block_child = self._has_block_child(el)
        if has_block_child:
            for child in list(el.children):
                if isinstance(child, Tag):
                    if child.name in _BLOCK_TAGS:
                        if len(paragraph._p) > 0:
                            run = paragraph.add_run()
                            run.add_break()
                            if target is not None:
                                target.append(run._r)
                        child_style = self._derive_inline_style(style, child)
                        self._render_inline_children(
                            child, paragraph, child_style, ctx, scope, target, preformatted
                        )
                    else:
                        self._render_inline(
                            child, paragraph, style, ctx, scope, target, preformatted
                        )
                elif isinstance(child, NavigableString) and not isinstance(
                    child, (Comment, Doctype, ProcessingInstruction)
                ):
                    normalized = (
                        str(child)
                        if preformatted
                        else _ASCII_WS_RE.sub(" ", str(child))
                    )
                    if preformatted or normalized.strip(" "):
                        self._append_text(paragraph, normalized, style, target)
            return

        self._render_inline_children(
            el, paragraph, style, ctx, scope, target, preformatted
        )

    def _candidate_image_sources(self, el: Tag) -> list[str]:
        candidates: list[str] = []

        def add(value: Any) -> None:
            text = str(value or "").strip()
            if text and text not in candidates:
                candidates.append(text)

        for attr in _LAZY_IMAGE_ATTRS:
            add(el.get(attr))
        for attr in ("data-srcset", "srcset"):
            for url in _srcset_urls(el.get(attr)):
                add(url)
        add(el.get("src"))
        return candidates

    def _render_inline_svg(
        self,
        el: Tag,
        paragraph: Any,
        style: InlineStyle,
        target: Any | None = None,
    ) -> None:
        declarations = self._declarations_for(el)
        width_raw = (
            declarations.get("width") if "width" in declarations else el.get("width")
        )
        height_raw = (
            declarations.get("height")
            if "height" in declarations
            else el.get("height")
        )
        alt = ""
        title_el = el.find("title")
        if title_el is not None:
            alt = " ".join(title_el.get_text(" ", strip=True).split())
        if not alt:
            alt = str(el.get("aria-label") or "").strip()
        try:
            svg_bytes = self._serialize_inline_svg(el)
        except Exception as exc:
            detail = str(exc).strip() or exc.__class__.__name__
            self.warn(f"Could not serialize inline SVG: {detail}")
            if alt:
                self._append_image_fallback(paragraph, alt, "inline-svg", style, target)
            return
        self._embed_svg_image(
            svg_bytes,
            paragraph,
            style,
            width_raw,
            height_raw,
            em_pt=style.font_size_pt or 11.0,
            alt=alt,
            name="inline-svg",
            target=target,
            label="element",
            inline=True,
        )

    def _render_image(
        self,
        el: Tag,
        paragraph: Any,
        style: InlineStyle,
        target: Any | None = None,
    ) -> None:
        alt = str(el.get("alt") or "").strip()
        candidates = self._candidate_image_sources(el)
        if not candidates:
            if alt:
                self._append_image_fallback(paragraph, alt, "", style, target)
            return

        declarations = self._declarations_for(el)
        em_pt = style.font_size_pt or 11.0
        width_raw = (
            declarations.get("width") if "width" in declarations else el.get("width")
        )
        height_raw = (
            declarations.get("height")
            if "height" in declarations
            else el.get("height")
        )

        # 1) Prefer anything already embedded in the archive or a data URI.
        blob: bytes | None = None
        mime = ""
        name = ""
        embedded_problem: str | None = None
        for src in candidates:
            found, found_mime, found_name, problem = self._load_embedded_image_source(
                src
            )
            if found is not None:
                blob, mime, name = found, found_mime, found_name
                break
            if embedded_problem is None and problem:
                embedded_problem = problem

        remote_candidates: list[str] = []
        for src in candidates:
            url = self._remote_url(src)
            if url and url not in remote_candidates:
                remote_candidates.append(url)

        # 2) Resolve missing images over the network unless disabled.
        remote_problem: str | None = None
        if blob is None and remote_candidates:
            if self.fetch_images:
                for url in remote_candidates[:_FETCH_MAX_CANDIDATES]:
                    found, found_mime, found_name, problem = self._fetch_remote_image(
                        url
                    )
                    if found is not None:
                        blob, mime, name = found, found_mime, found_name
                        break
                    if remote_problem is None and problem:
                        remote_problem = problem
            else:
                remote_problem = (
                    "Remote image was not fetched (network disabled): "
                    f"{self._short_url(remote_candidates[0])}"
                )

        if blob is None:
            problem = remote_problem or embedded_problem
            if problem:
                self.warn(problem)
            fallback_name = name
            if not fallback_name:
                if remote_candidates:
                    fallback_name = _basename(remote_candidates[0])
                else:
                    first_candidate = candidates[0]
                    fallback_name = (
                        ""
                        if first_candidate.lower().startswith("data:")
                        else _basename(first_candidate)
                    )
            self._append_image_fallback(paragraph, alt, fallback_name, style, target)
            return

        if self._is_svg_source(blob, mime, name):
            self._embed_svg_image(
                blob,
                paragraph,
                style,
                width_raw,
                height_raw,
                em_pt=em_pt,
                alt=alt,
                name=name,
                target=target,
                label=f"image '{name}'" if name and name != "data-uri" else "image",
                inline=False,
            )
            return

        prepared = self._prepare_image(blob, mime, name)
        if prepared is None:
            self._append_image_fallback(paragraph, alt, name, style, target)
            return

        native_w_px: float | None = None
        native_h_px: float | None = None
        try:
            info = DocxImage.from_blob(prepared)
            native_w_px = float(info.px_width)
            native_h_px = float(info.px_height)
        except Exception:
            pass
        width, height = self._resolve_display_size(
            width_raw, height_raw, em_pt, native_w_px, native_h_px
        )
        label = name if name and name != "data-uri" else (mime or "image")
        self._place_image(
            paragraph,
            prepared,
            width,
            height,
            alt=alt,
            name=name,
            style=style,
            target=target,
            label=label,
            mime=mime,
        )

    # -- document assembly ------------------------------------------------

    def _prepare_soup(self, html_text: str) -> Any:
        soup = BeautifulSoup(html_text, "html.parser")

        title_tag = None
        for candidate in soup.find_all("title"):
            if candidate.find_parent("svg") is None:
                title_tag = candidate
                break
        if title_tag is not None:
            self.title = " ".join(title_tag.get_text(" ", strip=True).split())

        base_tag = soup.find("base", href=True)
        if base_tag is not None:
            base_href = str(base_tag.get("href") or "").strip()
            if base_href:
                self.base_url = urljoin(self.archive.base_url, base_href)

        css_sources: list[str] = []
        for node in soup.find_all(["style", "link"]):
            if node.find_parent("svg") is not None:
                continue  # styles inside inline SVG belong to that SVG
            if node.name == "style":
                if _media_applies(node.get("media")):
                    css_sources.append(node.get_text() or "")
                continue
            rel = node.get("rel") or []
            if isinstance(rel, str):
                rel = rel.split()
            rel_tokens = [str(token).lower() for token in rel]
            href = node.get("href")
            if "stylesheet" not in rel_tokens or not href:
                continue
            if not _media_applies(node.get("media")):
                continue
            part = self._resolve_part(str(href), self.base_url)
            if part is None:
                continue
            href_path = urlparse(str(href)).path.lower()
            location_path = urlparse(part.content_location or "").path.lower()
            if part.is_css or href_path.endswith(".css") or location_path.endswith(".css"):
                css_sources.append(_part_text(part))
        self._build_css("\n".join(css_sources))

        head = soup.find("head")
        if head is not None:
            head.decompose()

        for tag_el in soup.find_all(
            lambda tag: isinstance(tag, Tag)
            and tag.name in _SKIP_TAGS
            and tag.find_parent("svg") is None
            and not getattr(tag, "decomposed", False)
        ):
            if not getattr(tag_el, "decomposed", False):
                tag_el.decompose()
        return soup

    def build(self, html_text: str | None = None) -> Any:
        if html_text is None:
            html_text = _part_text(self.archive.root)
        soup = self._prepare_soup(html_text)

        if self.title:
            self.doc.core_properties.title = self.title[:255]

        ctx = RenderContext(inline=InlineStyle())
        body_el = soup.find("body")
        if body_el is not None:
            html_el = soup.find("html")
            if html_el is not None and not self._is_hidden(html_el):
                ctx = self._context_for_block(html_el, ctx)
            if self._is_hidden(body_el):
                self.warn("The document body is hidden; the output is empty.")
                return self.doc
            ctx = self._context_for_block(body_el, ctx)
            root_el = body_el
        else:
            root_el = soup

        scope = FlowScope(container=self.doc)
        self._render_flow(root_el, scope, ctx)
        scope.current = None

        if not self.doc.paragraphs and not self.doc.tables:
            self.warn("No readable content was found in the archive.")
        return self.doc


# ---------------------------------------------------------------------------
# Conversion and CLI
# ---------------------------------------------------------------------------


def _convert_archive(
    archive: Archive,
    target: Path,
    *,
    page_size: str,
    landscape: bool,
    fetch_images: bool = True,
) -> list[str]:
    renderer = DocxRenderer(
        archive,
        page_size=page_size,
        landscape=landscape,
        fetch_images=fetch_images,
    )
    document = renderer.build()
    target.parent.mkdir(parents=True, exist_ok=True)

    temporary = target.with_name(f".{target.name}.{os.getpid()}.part.docx")
    try:
        document.save(str(temporary))
        os.replace(temporary, target)
    finally:
        if temporary.exists():
            temporary.unlink()
    return renderer.warnings


def convert_file(
    source: Path,
    target: Path,
    *,
    page_size: str = "A4",
    landscape: bool = False,
    fetch_images: bool = True,
) -> list[str]:
    """Convert one MHTML file to DOCX and return any non-fatal warnings."""
    archive = parse_mhtml(source)
    return _convert_archive(
        archive,
        target,
        page_size=page_size,
        landscape=landscape,
        fetch_images=fetch_images,
    )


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


def _plan_jobs(sources: list[Path], output: str | None) -> list[tuple[Path, Path]]:
    if not sources:
        return []

    output_path = Path(output).expanduser() if output else None
    if (
        output_path is not None
        and output_path.suffix.lower() == ".docx"
        and not output_path.is_dir()
    ):
        if len(sources) != 1:
            raise ValueError(
                "An output .docx file can only be used with a single input."
            )
        return [(sources[0], output_path)]

    if output_path is not None:
        output_path.mkdir(parents=True, exist_ok=True)
        targets = [output_path / f"{source.stem}.docx" for source in sources]
    else:
        targets = [source.with_suffix(".docx") for source in sources]

    seen: dict[Path, Path] = {}
    for source, target in zip(sources, targets):
        key = target.resolve()
        if key in seen:
            raise ValueError(
                f"Output name collision: {source} and {seen[key]} both map to {target}"
            )
        seen[key] = source
    return list(zip(sources, targets))


def _page_size_arg(value: str) -> str:
    lookup = {"a4": "A4", "letter": "Letter", "legal": "Legal"}
    key = value.strip().lower()
    if key not in lookup:
        raise argparse.ArgumentTypeError(
            f"invalid page size: {value!r} (choose from A4, Letter, Legal)"
        )
    return lookup[key]


def _missing_dependencies() -> list[str]:
    missing: list[str] = []
    for module, package in (("docx", "python-docx"), ("bs4", "beautifulsoup4")):
        if importlib.util.find_spec(module) is None:
            missing.append(package)
    if _IMPORT_ERROR is not None and not missing:
        missing.append("python-docx / beautifulsoup4")
    return missing


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert MHTML/MHT web archives to editable Word (.docx) documents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Dependencies:\n"
            "  pip install python-docx beautifulsoup4\n"
            "  pip install pillow cairosvg   # optional: extra raster formats and SVG\n\n"
            "The output is an editable Word document with headings, paragraphs, "
            "lists, tables, links and embedded images. Chinese text uses 宋体, "
            "Latin text uses Times New Roman, and code uses Consolas. Images "
            "missing from the archive are downloaded over HTTP(S) by default; "
            "pass --no-fetch-images for an offline conversion. Complex CSS "
            "layouts, scripts and forms are not reproduced."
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
        help="Output DOCX file (single input) or output directory",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Search input folders recursively",
    )
    parser.add_argument(
        "--page-size",
        type=_page_size_arg,
        default="A4",
        help="Paper size: A4 (default), Letter, or Legal",
    )
    parser.add_argument(
        "--landscape",
        action="store_true",
        help="Use landscape orientation",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Replace existing DOCX files",
    )
    parser.add_argument(
        "--no-fetch-images",
        dest="fetch_images",
        action="store_false",
        default=True,
        help="Do not download images that are missing from the archive",
    )
    parser.add_argument("--version", action="version", version="mhtml_to_docx 1.2")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        sources = _collect_sources(args.inputs, args.recursive)
        jobs = _plan_jobs(sources, args.output)
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if not jobs:
        print("No MHTML/MHT files found.")
        return 0

    pending: list[tuple[Path, Path]] = []
    for source, target in jobs:
        if target.exists() and not args.overwrite:
            print(f"Skipping (already exists): {target}")
        else:
            pending.append((source, target))
    if not pending:
        return 0

    missing = _missing_dependencies()
    if missing:
        print(
            "Missing Python dependencies: " + ", ".join(missing) + "\n"
            "Install them with:\n"
            "  pip install python-docx beautifulsoup4\n"
            "  pip install pillow cairosvg   # optional: extra image formats and SVG",
            file=sys.stderr,
        )
        return 2

    failures = 0
    for source, target in pending:
        print(f"Converting: {source}", flush=True)
        print(f"        to: {target}", flush=True)
        try:
            archive = parse_mhtml(source)
            resource_count = len(archive.parts) - len(archive.html_parts)
            print(
                f"  {len(archive.parts)} MIME parts, "
                f"{len(archive.html_parts)} HTML, {resource_count} resources",
                flush=True,
            )
            warnings = _convert_archive(
                archive,
                target,
                page_size=args.page_size,
                landscape=args.landscape,
                fetch_images=args.fetch_images,
            )
            for message in warnings[:20]:
                print(f"  Warning: {message}", file=sys.stderr)
            if len(warnings) > 20:
                print(
                    f"  Warning: {len(warnings) - 20} more warning(s) omitted",
                    file=sys.stderr,
                )
        except Exception as exc:
            failures += 1
            print(f"  ERROR: {exc}", file=sys.stderr)

    if failures:
        print(f"Finished with {failures} failed conversion(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
