"""Turning text into a label sized for a particular printer and tape.

The `ptouch` library owns the hard parts -- per-printer pin configurations, the
raster format, the cut commands. This module is the thin layer above it: pick a
font, pick a tape, hand back something printable (and previewable).
"""

from __future__ import annotations

import io
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import segno
from ptouch import (
    PTE550W,
    PTP750W,
    PTP900,
    PTP900W,
    PTP910BT,
    PTP950NW,
    LabelPrinter,
    PTP710BT,
    Tape3_5mm,
    Tape6mm,
    Tape9mm,
    Tape12mm,
    Tape18mm,
    Tape24mm,
    Tape36mm,
    Label,
)

MODELS: dict[str, type[LabelPrinter]] = {
    "PT-P710BT": PTP710BT,
    "PT-E550W": PTE550W,
    "PT-P750W": PTP750W,
    "PT-P900": PTP900,
    "PT-P900W": PTP900W,
    "PT-P910BT": PTP910BT,
    "PT-P950NW": PTP950NW,
}

# Tape width in mm -> the library's tape class. Which of these a given printer
# actually accepts comes from its own PIN_CONFIGS, not from this table.
TAPES = {
    3.5: Tape3_5mm,
    6: Tape6mm,
    9: Tape9mm,
    12: Tape12mm,
    18: Tape18mm,
    24: Tape24mm,
    36: Tape36mm,
}

# First one present wins.
#
# Regular weights, not bold: P-touch's own default face is Helsinki Regular, and
# bold reads heavy on narrow tape.
#
# Helsinki itself is Brother's font, shipped with P-touch Editor. It is not
# redistributed here -- this only looks for a copy you already have installed, and
# falls back to a free Helvetica-metric clone (Nimbus Sans) otherwise.
BROTHER_FONT_DIR = (
    "/Applications/Brother P-touch Editor.app/Contents/Frameworks"
    "/BRLBXWrapperMac.framework/Versions/A/Resources/fonts.bundle"
)

FONT_CANDIDATES = [
    f"{BROTHER_FONT_DIR}/BRHELRS0.TTF",                        # Helsinki Regular
    "/usr/share/fonts/opentype/urw-base35/NimbusSans-Regular.otf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
]

# Convenience names for PTOUCH_FONT, so a compose file can say "helsinki-narrow"
# rather than carry an absolute path.
FONT_ALIASES = {
    "helsinki": f"{BROTHER_FONT_DIR}/BRHELRS0.TTF",
    "helsinki-bold": f"{BROTHER_FONT_DIR}/BRHELBS0.TTF",
    "helsinki-narrow": f"{BROTHER_FONT_DIR}/BRHENRS0.TTF",
    "brussels": f"{BROTHER_FONT_DIR}/BRBRURS0.TTF",
}

ALIGNMENTS = ("left", "center", "right")

# Blank columns at each end of the label, on top of the tape margin the printer
# feeds. Keeps text off the cut edge.
LEAD_IN_PX = 12

# Largest type, as a fraction of the printable height. Matches what the library's
# own auto-sizing uses, and leaves a little air top and bottom.
MAX_FILL = 0.80

# Rows of white kept at the top and bottom of the printable area, so ink never
# runs right to the edge (which multi-line labels otherwise do).
EDGE_GUARD_PX = 2

# Below this the type is not worth printing; we refuse rather than shrink further.
MIN_PT = 6


class LabelError(ValueError):
    """The label could not be built. The message is safe to show a user."""


# The printer's own conversion: anything at least half covered becomes a dot.
_THRESHOLD = [0] * 128 + [255] * 128


def to_bitmap(image: Image.Image) -> Image.Image:
    """Exactly what the printer will put on the tape."""
    return image.convert("L").point(_THRESHOLD, mode="1")


@dataclass
class BuiltLabel:
    label: Label
    tape_mm: float
    tape_cls: type
    print_pins: int
    dpi: int
    image: Image.Image
    x_scale: int = 1
    font_file: str | None = None

    @property
    def size_mm(self) -> tuple[float, float]:
        # Across the tape the resolution is fixed by the print head; along it a
        # high-resolution feed fits x_scale times as many dots into the same mm.
        return (
            self.image.width * 25.4 / (self.dpi * self.x_scale),
            self.image.height * 25.4 / self.dpi,
        )

    def again(self) -> "BuiltLabel":
        """A second label over the same rendered image.

        Printing the same `Label` object twice happens to work today -- `prepare`
        is a no-op for a plain Label and `print` reads the image without touching
        it -- but the library is free to change that, and a copy costs only the
        wrapper. The pixels are shared, so a batch of twenty copies renders once.
        """
        return replace(self, label=Label(self.image, self.tape_cls))

    def png(self) -> bytes:
        """Preview as the printer will render it, thresholded rather than greyscale.

        A smooth antialiased preview would flatter the result: none of that grey
        reaches the tape.
        """
        buf = io.BytesIO()
        to_bitmap(self.image).save(buf, format="PNG")
        return buf.getvalue()


_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_MAX_FONT_BYTES = 5 * 1024 * 1024
_FONT_MAGICS = (b"\x00\x01\x00\x00", b"OTTO", b"true", b"ttcf")


def _normalize_alias(alias: str) -> str:
    clean = alias.strip().lower().replace(" ", "_")
    if not _ALIAS_RE.match(clean):
        raise LabelError(
            f"invalid alias {alias!r}; use 1-48 letters, numbers, hyphens, or underscores"
        )
    if clean == "default":
        raise LabelError("cannot override the reserved 'default' alias")
    return clean


def _canonical_alias_key(name: str) -> str:
    return re.sub(r"[\s-]+", "_", name.strip().lower())


def _safe_font_slug(family: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", family.strip().lower()).strip("-")
    if not slug:
        raise LabelError(f"invalid font name {family!r}")
    return slug


def _aliases_path(cache_dir: str | Path) -> Path:
    return Path(cache_dir) / "aliases.json"


def _load_font_manifest(font_dir: str | Path | None) -> dict[str, str]:
    """Read optional alias -> filename mappings from `<font_dir>/fonts.json`."""
    if not font_dir:
        return {}
    return _read_manifest_file(Path(font_dir) / "fonts.json", Path(font_dir))


def _read_manifest_file(manifest: Path, root: Path) -> dict[str, str]:
    if not manifest.is_file():
        return {}
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LabelError(f"could not read font manifest {manifest}: {exc}") from exc
    if not isinstance(raw, dict):
        raise LabelError(f"font manifest {manifest} must be a JSON object")
    out: dict[str, str] = {}
    for alias, target in raw.items():
        if not isinstance(alias, str):
            continue
        if isinstance(target, dict):
            file_ref = target.get("file")
        elif isinstance(target, str):
            file_ref = target
        else:
            continue
        if not isinstance(file_ref, str) or not file_ref.strip():
            continue
        p = Path(file_ref)
        out[alias.strip().lower()] = str(p if p.is_absolute() else root / p)
    return out


def _read_aliases_raw(cache_dir: str | Path | None) -> dict[str, str | dict]:
    if not cache_dir:
        return {}
    manifest = _aliases_path(cache_dir)
    if not manifest.is_file():
        return {}
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LabelError(f"could not read font manifest {manifest}: {exc}") from exc
    if not isinstance(raw, dict):
        raise LabelError(f"font manifest {manifest} must be a JSON object")
    out: dict[str, str | dict] = {}
    for alias, entry in raw.items():
        if not isinstance(alias, str):
            continue
        if isinstance(entry, str) and entry.strip():
            out[alias.strip().lower()] = entry
        elif isinstance(entry, dict) and isinstance(entry.get("file"), str) and entry["file"].strip():
            out[alias.strip().lower()] = dict(entry)
    return out


def _read_aliases_meta(cache_dir: str | Path | None) -> dict[str, dict[str, str | int | None]]:
    """Return resolved custom alias metadata for entries whose font file exists."""
    if not cache_dir:
        return {}
    root = Path(cache_dir)
    raw = _read_aliases_raw(root)
    meta: dict[str, dict[str, str | int | None]] = {}
    for alias, entry in raw.items():
        if isinstance(entry, dict):
            file_ref = str(entry["file"])
            font_name = entry.get("font") if isinstance(entry.get("font"), str) else None
            raw_w = entry.get("weight")
            weight = int(raw_w) if isinstance(raw_w, int) and not isinstance(raw_w, bool) else None
        else:
            file_ref = entry
            font_name = None
            weight = None
        p = Path(file_ref)
        full = p if p.is_absolute() else root / p
        if not full.is_file():
            continue
        meta[alias] = {
            "path": str(full),
            "file": full.name,
            "font": font_name,
            "weight": weight,
        }
    return meta


def _font_registry(
    font_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    include_cache_stems: bool = False,
) -> dict[str, str]:
    """Merge built-in aliases, fonts.json entries, and user aliases.

    Raw unaliased `.ttf` files in `cache_dir` are intentionally excluded unless
    `include_cache_stems=True` so on-demand Google Fonts downloads don't pollute
    listings or accidentally hijack explicit weight lookups.
    """
    registry: dict[str, str] = {}
    for name, path in FONT_ALIASES.items():
        if Path(path).is_file():
            registry[name.lower()] = path
    if font_dir:
        root = Path(font_dir)
        for name, path in _read_manifest_file(root / "fonts.json", root).items():
            if Path(path).is_file():
                registry[name] = path
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                if entry.is_file() and entry.suffix.lower() in {".ttf", ".otf"}:
                    registry.setdefault(entry.stem.lower(), str(entry))
    if cache_dir:
        for name, info in _read_aliases_meta(cache_dir).items():
            registry[name] = str(info["path"])
        if include_cache_stems:
            root = Path(cache_dir)
            if root.is_dir():
                for entry in sorted(root.iterdir()):
                    if entry.is_file() and entry.suffix.lower() in {".ttf", ".otf"}:
                        registry.setdefault(entry.stem.lower(), str(entry))
    return registry


_WEIGHT_NAMES = {
    "thin": 100,
    "extralight": 200,
    "light": 300,
    "regular": 400,
    "normal": 400,
    "medium": 500,
    "semibold": 600,
    "bold": 700,
    "extrabold": 800,
    "black": 900,
}

_TWO_WORD_WEIGHTS = {
    "extra light": 200,
    "ultra light": 200,
    "semi bold": 600,
    "extra bold": 800,
    "ultra bold": 800,
}


def _parse_font_spec(spec: str) -> tuple[str, int | None]:
    """Split `'Cormorant Garamond:700'`, `'Montserrat Bold'`, `'Lora Semi Bold'` into (family, weight)."""
    text = spec.strip()
    if ":" in text:
        fam, raw_w = text.rsplit(":", 1)
        fam = fam.strip()
        raw_w = raw_w.strip().lower()
        if fam:
            if raw_w.isdigit() and 100 <= int(raw_w) <= 900:
                return fam, int(raw_w)
            if raw_w in _WEIGHT_NAMES:
                return fam, _WEIGHT_NAMES[raw_w]
            if raw_w in _TWO_WORD_WEIGHTS:
                return fam, _TWO_WORD_WEIGHTS[raw_w]
            normalized_w = re.sub(r"[\s_-]+", " ", raw_w)
            if normalized_w in _TWO_WORD_WEIGHTS:
                return fam, _TWO_WORD_WEIGHTS[normalized_w]

    # Split on spaces, hyphens, or underscores, keeping at least one token for family.
    tokens = [t for t in re.split(r"[\s_-]+", text) if t]
    if len(tokens) >= 3:
        tail2 = f"{tokens[-2].lower()} {tokens[-1].lower()}"
        if tail2 in _TWO_WORD_WEIGHTS:
            return " ".join(tokens[:-2]), _TWO_WORD_WEIGHTS[tail2]
    if len(tokens) >= 2:
        tail = tokens[-1].lower()
        if tail.isdigit() and 100 <= int(tail) <= 900:
            return " ".join(tokens[:-1]), int(tail)
        if tail in _WEIGHT_NAMES:
            return " ".join(tokens[:-1]), _WEIGHT_NAMES[tail]
    return text, None


def fetch_google_font(
    family: str,
    cache_dir: str | Path,
    weight: int | None = None,
) -> Path:
    """Fetch a static TTF from Google Fonts into `cache_dir` (cached on disk)."""
    raw_name = family.strip()
    if not raw_name or len(raw_name) > 80 or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
        raise LabelError(f"invalid Google Font name {family!r}")
    name, parsed_weight = _parse_font_spec(raw_name)
    explicit_weight = weight if weight is not None else parsed_weight
    query_family = re.sub(r"[_-]+", " ", name).strip()
    if not query_family:
        raise LabelError(f"invalid Google Font name {family!r}")

    root = Path(cache_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LabelError(f"font cache directory {root} is not writable: {exc}") from exc

    slug = _safe_font_slug(query_family)

    # Check disk cache before making any network call.
    if explicit_weight is not None:
        dest = root / f"{slug}-{explicit_weight}.ttf"
        if dest.is_file():
            return dest
        candidates: list[int] = [explicit_weight]
    else:
        for candidate_name in (f"{slug}-500.ttf", f"{slug}-400.ttf", f"{slug}.ttf"):
            cached = root / candidate_name
            if cached.is_file():
                return cached
        candidates = [500, 400]

    css = ""
    chosen_weight = candidates[0]
    last_err: Exception | None = None
    for w in candidates:
        url = (
            f"https://fonts.googleapis.com/css2?"
            f"family={urllib.parse.quote_plus(query_family)}:wght@{w}"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Python-urllib/3.13"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            if "url(https://fonts.gstatic.com/" in body:
                css = body
                chosen_weight = w
                break
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
    if not css:
        if explicit_weight is not None:
            detail = f": {last_err}" if last_err else ""
            raise LabelError(
                f"Google Font {query_family!r} weight {explicit_weight} not found{detail}"
            )
        detail = f": {last_err}" if last_err else ""
        raise LabelError(f"Google Font {query_family!r} not found{detail}")

    matches = re.findall(r"url\((https://fonts\.gstatic\.com/[^)]+\.ttf)\)", css)
    if not matches:
        raise LabelError(f"no downloadable TTF found on Google Fonts for {query_family!r}")

    dest = root / f"{slug}-{chosen_weight}.ttf"
    if dest.is_file():
        return dest

    ttf_req = urllib.request.Request(matches[0], headers={"User-Agent": "Python-urllib/3.13"})
    try:
        with urllib.request.urlopen(ttf_req, timeout=20) as resp:
            data = resp.read(_MAX_FONT_BYTES + 1)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise LabelError(f"failed downloading font file for {query_family!r}: {exc}") from exc

    if len(data) > _MAX_FONT_BYTES:
        raise LabelError(f"font file for {query_family!r} exceeds size limit")
    if data[:4] not in _FONT_MAGICS:
        raise LabelError(f"downloaded file for {query_family!r} is not a valid TTF/OTF font")

    tmp = dest.with_suffix(".ttf.tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return dest


def set_font_alias(
    alias: str,
    font_name: str,
    font_dir: str | Path | None = None,
    cache_dir: str | Path | None = None,
    weight: int | None = None,
) -> dict[str, str | int | None]:
    """Bind a friendly alias to a local font or fetch it from Google Fonts."""
    if not cache_dir:
        raise LabelError("PTOUCH_FONT_CACHE_DIR is not configured")
    clean_alias = _normalize_alias(alias)
    wanted = font_name.strip()
    if not wanted:
        raise LabelError("font name is empty")

    parsed_family, parsed_weight = _parse_font_spec(wanted)
    effective_weight = weight if weight is not None else parsed_weight

    root = Path(cache_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LabelError(f"font cache directory {root} is not writable: {exc}") from exc

    # Only match an existing local alias when no explicit weight was requested,
    # so an alias like "cormorant" (weight 500) never hijacks a weight-700 request.
    target_path: Path | None = None
    source = "google-fonts"
    if effective_weight is None:
        registry = _font_registry(font_dir=font_dir, cache_dir=root)
        canon = _canonical_alias_key(wanted)
        matched = registry.get(wanted.lower())
        if matched is None:
            for k, v in registry.items():
                if _canonical_alias_key(k) == canon:
                    matched = v
                    break
        if matched is not None:
            target_path = Path(matched)
            source = "local"

    if target_path is None:
        target_path = fetch_google_font(parsed_family, root, weight=effective_weight)
        source = "google-fonts"

    manifest = _aliases_path(root)
    existing = _read_aliases_raw(root)
    # Store relative path when inside cache_dir so volumes stay portable.
    try:
        stored = target_path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        stored = str(target_path)

    existing[clean_alias] = {
        "file": stored,
        "font": parsed_family,
        "weight": effective_weight,
    }

    tmp = manifest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest)
    return {
        "alias": clean_alias,
        "font": parsed_family,
        "weight": effective_weight,
        "file": target_path.name,
        "source": source,
    }


def delete_font_alias(alias: str, cache_dir: str | Path | None = None) -> bool:
    """Remove a user-defined alias from `<cache_dir>/aliases.json`."""
    if not cache_dir:
        return False
    clean_alias = _normalize_alias(alias)
    root = Path(cache_dir)
    manifest = _aliases_path(root)
    if not manifest.is_file():
        return False
    raw = _read_aliases_raw(root)
    match_key: str | None = None
    if clean_alias in raw:
        match_key = clean_alias
    else:
        for k in raw:
            if _canonical_alias_key(k) == clean_alias:
                match_key = k
                break
    if match_key is None:
        return False
    del raw[match_key]
    tmp = manifest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest)
    return True


def list_fonts(
    font_dir: str | Path | None = None,
    default_font: str | None = None,
    cache_dir: str | Path | None = None,
) -> list[dict[str, object]]:
    """Return clean, deduplicated built-in fonts and user-defined custom aliases."""
    default_path = resolve_font(
        None, font_dir=font_dir, default_font=default_font, cache_dir=cache_dir
    )
    default_resolved = str(Path(default_path).resolve())

    builtin_by_path: dict[str, dict[str, object]] = {}

    def _add_builtin(alias: str, path_str: str) -> None:
        p = Path(path_str)
        if not p.is_file():
            return
        resolved = str(p.resolve())
        if resolved not in builtin_by_path:
            builtin_by_path[resolved] = {
                "name": alias,
                "aliases": [],
                "file": p.name,
                "default": resolved == default_resolved,
                "source": "builtin",
            }
        else:
            entry = builtin_by_path[resolved]
            if alias != entry["name"]:
                syns = entry["aliases"]
                assert isinstance(syns, list)
                if alias not in syns:
                    syns.append(alias)

    manifest_entries: dict[str, str] = {}
    if font_dir:
        root = Path(font_dir)
        manifest_entries = _read_manifest_file(root / "fonts.json", root)
        for alias, path_str in manifest_entries.items():
            _add_builtin(alias, path_str)
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                if entry.is_file() and entry.suffix.lower() in {".ttf", ".otf"}:
                    resolved = str(entry.resolve())
                    if resolved not in builtin_by_path:
                        _add_builtin(entry.stem.lower(), str(entry))

    if not manifest_entries:
        for alias, path_str in FONT_ALIASES.items():
            _add_builtin(alias.lower(), path_str)

    items: list[dict[str, object]] = list(builtin_by_path.values())

    if cache_dir:
        for alias, info in _read_aliases_meta(cache_dir).items():
            custom_entry: dict[str, object] = {
                "name": alias,
                "file": info["file"],
                "default": False,
                "source": "custom",
            }
            if info["font"] is not None:
                custom_entry["font"] = info["font"]
            if info["weight"] is not None:
                custom_entry["weight"] = info["weight"]
            items.append(custom_entry)

    if not items:
        items.append(
            {
                "name": "default",
                "aliases": [],
                "file": Path(default_path).name,
                "default": True,
                "source": "builtin",
            }
        )
    return items


def resolve_font(
    spec: str | None,
    font_dir: str | Path | None = None,
    default_font: str | None = None,
    cache_dir: str | Path | None = None,
    allow_path: bool = False,
) -> str:
    """Turn a font alias (or, when `allow_path=True`, a path) into a font file path."""
    wanted = spec.strip() if spec else ""
    if wanted.lower() == "default":
        wanted = ""
    if not wanted and default_font:
        wanted = default_font.strip()
        allow_path = True

    if wanted:
        key = wanted.lower()
        canon = _canonical_alias_key(wanted)
        registry = _font_registry(font_dir, cache_dir=cache_dir)
        if key in registry:
            return registry[key]
        for reg_key, reg_path in registry.items():
            if _canonical_alias_key(reg_key) == canon:
                return reg_path
        if allow_path:
            if key in FONT_ALIASES:
                path = FONT_ALIASES[key]
            elif font_dir and not Path(wanted).is_absolute() and (Path(font_dir) / wanted).is_file():
                path = str(Path(font_dir) / wanted)
            elif cache_dir and not Path(wanted).is_absolute() and (Path(cache_dir) / wanted).is_file():
                path = str(Path(cache_dir) / wanted)
            else:
                path = wanted
            if Path(path).is_file():
                return path
        if cache_dir and not allow_path:
            if "/" not in wanted and "\\" not in wanted and ".." not in wanted:
                try:
                    return str(fetch_google_font(wanted, cache_dir))
                except LabelError as exc:
                    if "not found" in str(exc).lower():
                        raise
                    known = ", ".join(sorted(registry or FONT_ALIASES))
                    raise LabelError(f"font {wanted!r} not found ({exc}). Aliases: {known}") from exc
        known = ", ".join(sorted(registry or FONT_ALIASES))
        raise LabelError(f"font {wanted!r} not found. Aliases: {known}")
    for path in FONT_CANDIDATES:
        if Path(path).is_file():
            return path
    raise LabelError(
        "no usable font found. Install fonts-urw-base35, or set PTOUCH_FONT to a "
        "font file."
    )


def render_text(
    lines: list[str],
    height_px: int,
    font_path: str,
    align: str = "center",
    pad_px: int = LEAD_IN_PX,
    x_scale: int = 1,
) -> Image.Image:
    """Lay out `lines` in an image exactly `height_px` tall.

    Vertical placement centres the *body* of the text -- cap top of the first line
    down to the baseline of the last -- rather than the ink bounding box. Those are
    not the same thing: a descender drags the ink box down, which pushes the visible
    letters up by half the tail. On 12mm tape the `y` in "To Dry Cleaner" shifts the
    whole word 0.56mm high, which is plainly visible on a 10mm-tall label, while
    all-caps text looks fine. Centring on the baseline makes every label sit the
    same way regardless of which glyphs happen to be in it.

    Rendered greyscale, not 1-bit. The printer is black-and-white and the library
    hard-thresholds at 50% coverage, but drawing straight into mode "1" uses
    FreeType's monochrome rasteriser, whose glyphs are visibly chunkier than an
    antialiased render thresholded at the same level.

    `x_scale` > 1 renders at that multiple along the tape, for printers that can
    feed at a higher resolution than their print head is wide. Type is drawn at
    `x_scale` times the size and then squeezed back vertically, so the glyphs keep
    their proportions but gain horizontal detail -- which is where the staircase on
    curves and diagonals lives.
    """
    if x_scale > 1:
        tall = render_text(lines, height_px * x_scale, font_path, align, pad_px * x_scale)
        return tall.resize((tall.width, height_px), Image.LANCZOS)

    def layout(size: int):
        try:
            font = ImageFont.truetype(font_path, size)
            ascent, _ = font.getmetrics()
            advance = sum(font.getmetrics())            # natural line height
            boxes = [font.getbbox(ln) for ln in lines]
        except OSError as exc:
            raise LabelError(f"could not render with font {Path(font_path).name!r}: {exc}") from exc
        width = max(b[2] - b[0] for b in boxes)
        cap_top = boxes[0][1]                       # ink top of the first line
        baseline_last = (len(lines) - 1) * advance + ascent
        ink_top = cap_top
        ink_bottom = max(b[3] + i * advance for i, b in enumerate(boxes))
        return font, ascent, advance, boxes, width, ink_top, ink_bottom, baseline_last

    # Largest size whose ink still fits the printable height, edge guard included.
    usable = height_px - 2 * EDGE_GUARD_PX
    lo, hi, best = MIN_PT, max(MIN_PT + 2, int(height_px * MAX_FILL)), None
    while lo <= hi:
        mid = (lo + hi) // 2
        *_, ink_top, ink_bottom, _ = layout(mid)
        if ink_bottom - ink_top <= usable:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1

    if best is None:
        # Nothing fits, even at the smallest legible size. Rendering anyway would
        # draw the overflowing lines outside the image and lose them silently --
        # eight lines on 3.5mm tape came out identical to three.
        *_, ink_top, ink_bottom, _ = layout(MIN_PT)
        raise LabelError(
            f"{len(lines)} lines do not fit {height_px} printable dots even at "
            f"{MIN_PT}pt (needs {ink_bottom - ink_top}). Use fewer lines, shorter "
            "text, or wider tape."
        )

    font, ascent, advance, boxes, width, cap_top, ink_bottom, baseline_last = layout(best)

    img = Image.new("L", (width + 2 * pad_px, height_px), 255)   # 255 = white
    draw = ImageDraw.Draw(img)

    # Put the midpoint of (cap top .. last baseline) on the centre line.
    origin_y = round(height_px / 2 - (cap_top + baseline_last) / 2)
    # ...but never let a descender or an ascender fall off the tape.
    origin_y = min(origin_y, height_px - EDGE_GUARD_PX - 1 - ink_bottom)
    origin_y = max(origin_y, EDGE_GUARD_PX - cap_top)

    for i, (line, box) in enumerate(zip(lines, boxes)):
        line_w = box[2] - box[0]
        if align == "left":
            x = pad_px
        elif align == "right":
            x = img.width - pad_px - line_w
        else:
            x = (img.width - line_w) // 2
        draw.text((x - box[0], origin_y + i * advance), line, font=font, fill=0)

    return img


# Minimum QR module height in printer dots (at 180 dpi, 2 dots = 0.282 mm — the
# practical floor for phone cameras and thermal dot bleed).
MIN_QR_MODULE_PX = 2


def render_qr(data: str, height_px: int, x_scale: int = 1) -> Image.Image:
    """Render a QR code fitted to `height_px` without antialiasing.

    Encodes at error correction M, falling back to L if the payload would be too
    dense for at least `MIN_QR_MODULE_PX` dots per module on the available tape
    height. Module width scales by `x_scale` so high-resolution feeds print a
    geometric square.
    """
    if not data:
        raise LabelError("qr data is empty")
    usable_h = height_px - 2 * EDGE_GUARD_PX
    rows: list[list[int]] | None = None
    mod_h = 0
    for level in ("m", "l"):
        try:
            code = segno.make(data, error=level, micro=False)
        except ValueError:
            continue
        candidate_rows = [list(r) for r in code.matrix_iter(scale=1, border=1)]
        candidate_mod_h = usable_h // len(candidate_rows)
        if candidate_mod_h >= MIN_QR_MODULE_PX:
            rows = candidate_rows
            mod_h = candidate_mod_h
            break
    if rows is None or mod_h < MIN_QR_MODULE_PX:
        raise LabelError(
            f"QR payload is too dense to scan reliably in {height_px} printable dots "
            f"(needs at least {MIN_QR_MODULE_PX} dots/module). Use a shorter payload or wider tape."
        )

    n_rows = len(rows)
    n_cols = len(rows[0])
    mod_w = mod_h * x_scale
    qr_h = n_rows * mod_h
    qr_w = n_cols * mod_w
    img = Image.new("L", (qr_w, height_px), 255)
    draw = ImageDraw.Draw(img)
    y_offset = (height_px - qr_h) // 2
    for r, row in enumerate(rows):
        y0 = y_offset + r * mod_h
        y1 = y0 + mod_h - 1
        for c, dark in enumerate(row):
            if dark:
                x0 = c * mod_w
                x1 = x0 + mod_w - 1
                draw.rectangle([x0, y0, x1, y1], fill=0)
    return img


def resolve_model(name: str) -> type[LabelPrinter]:
    try:
        return MODELS[name.upper()]
    except KeyError:
        raise LabelError(
            f"unknown printer model {name!r}; known models: {', '.join(sorted(MODELS))}"
        ) from None


def supported_tape_mm(model: type[LabelPrinter]) -> list[float]:
    """Tape widths this printer has a pin configuration for, narrowest first."""
    by_class = {cls: mm for mm, cls in TAPES.items()}
    return sorted(by_class[cls] for cls in model.PIN_CONFIGS if cls in by_class)


def build(
    text: str,
    tape_mm: float,
    model: type[LabelPrinter],
    align: str = "center",
    font: str | None = None,
    x_scale: int = 1,
    font_dir: str | Path | None = None,
    default_font: str | None = None,
    cache_dir: str | Path | None = None,
    qr: str | None = None,
) -> BuiltLabel:
    """Render `text` and/or `qr` for `tape_mm` tape on `model`.

    Height comes from the printer's own pin configuration for that tape -- the
    printable dot count, which is narrower than the tape itself because the edge
    pins are unused.
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    qr_data = qr.strip() if qr is not None else ""
    if qr is not None and not qr_data:
        raise LabelError("qr data is empty")
    if not lines and not qr_data:
        raise LabelError("label text is empty")
    if align not in ALIGNMENTS:
        raise LabelError(f"align must be one of {', '.join(ALIGNMENTS)}")

    tape_cls = TAPES.get(tape_mm)
    if tape_cls is None:
        raise LabelError(f"unknown tape width {tape_mm}mm; known: {sorted(TAPES)}")

    config = model.PIN_CONFIGS.get(tape_cls)
    if config is None:
        supported = ", ".join(f"{mm}mm" for mm in supported_tape_mm(model))
        raise LabelError(
            f"{model.__name__} does not support {tape_mm}mm tape. Supported: {supported}"
        )

    dpi = model.RESOLUTION_DPI
    font_path = (
        resolve_font(
            font,
            font_dir=font_dir,
            default_font=default_font,
            cache_dir=cache_dir,
            allow_path=bool(font and default_font and font == default_font),
        )
        if lines
        else None
    )
    if qr_data:
        qr_img = render_qr(qr_data, config.print_pins, x_scale=x_scale)
        pad = LEAD_IN_PX * x_scale
        if lines and font_path is not None:
            text_img = render_text(
                lines,
                config.print_pins,
                font_path,
                align=align,
                pad_px=0,
                x_scale=x_scale,
            )
            gap = LEAD_IN_PX * x_scale
            image = Image.new(
                "L",
                (pad + qr_img.width + gap + text_img.width + pad, config.print_pins),
                255,
            )
            image.paste(qr_img, (pad, 0))
            image.paste(text_img, (pad + qr_img.width + gap, 0))
        else:
            image = Image.new("L", (pad + qr_img.width + pad, config.print_pins), 255)
            image.paste(qr_img, (pad, 0))
    else:
        assert font_path is not None
        image = render_text(
            lines,
            config.print_pins,
            font_path,
            align=align,
            pad_px=LEAD_IN_PX,
            x_scale=x_scale,
        )
    label = Label(image, tape_cls)
    return BuiltLabel(
        label=label,
        image=image,
        tape_mm=tape_mm,
        tape_cls=tape_cls,
        print_pins=config.print_pins,
        dpi=dpi,
        x_scale=x_scale,
        font_file=font_path,
    )


def render_swatch(
    text: str,
    tape_mm: float,
    model: type[LabelPrinter],
    font_dir: str | Path | None = None,
    default_font: str | None = None,
    x_scale: int = 1,
    cache_dir: str | Path | None = None,
) -> bytes:
    """Render a specimen PNG showing every available font as a 1-bit label preview."""
    fonts = list_fonts(
        font_dir=font_dir, default_font=default_font, cache_dir=cache_dir
    )
    rows: list[tuple[str, Image.Image]] = []
    seen_resolved: set[str] = set()
    for entry in fonts:
        name = str(entry["name"])
        try:
            resolved = resolve_font(
                name,
                font_dir=font_dir,
                default_font=default_font,
                cache_dir=cache_dir,
            )
            resolved_key = str(Path(resolved).resolve())
            if resolved_key in seen_resolved and entry.get("source") != "custom":
                continue
            seen_resolved.add(resolved_key)
            built = build(
                text,
                tape_mm,
                model,
                align="left",
                font=name,
                x_scale=x_scale,
                font_dir=font_dir,
                default_font=default_font,
                cache_dir=cache_dir,
            )
        except LabelError:
            continue
        caption = f"{name} (default)" if entry["default"] and name != "default" else name
        img = built.image
        if x_scale > 1:
            # High-res feeds pack x_scale times as many dots along the tape; downscale
            # greyscale first, then threshold so the swatch stays strictly 1-bit.
            img = img.resize((max(1, img.width // x_scale), img.height), Image.LANCZOS)
        rows.append((caption, to_bitmap(img).convert("RGB")))

    if not rows:
        raise LabelError("no loadable fonts available for swatch")

    ui_font_path = resolve_font(
        None, font_dir=font_dir, default_font=default_font, cache_dir=cache_dir
    )
    title_font = ImageFont.truetype(ui_font_path, 22)
    label_font = ImageFont.truetype(ui_font_path, 18)

    pad = 24
    row_gap = 18
    gutter = 24
    header_h = 64
    title = f"P-touch Font Swatch  ·  {tape_mm:g} mm tape  ·  {model.__name__}  ·  1-bit preview"
    title_w = title_font.getbbox(title)[2]
    name_col_w = max(180, max(label_font.getbbox(name)[2] for name, _ in rows) + 16)
    strip_max_w = max(img.width for _, img in rows)
    strip_h = rows[0][1].height

    canvas_w = max(
        pad * 2 + name_col_w + gutter + strip_max_w + 16,
        pad * 2 + title_w,
    )
    canvas_h = header_h + len(rows) * (strip_h + row_gap) - row_gap + pad
    canvas = Image.new("RGB", (canvas_w, canvas_h), (244, 245, 247))
    draw = ImageDraw.Draw(canvas)

    draw.text(
        (pad, 18),
        title,
        font=title_font,
        fill=(30, 34, 40),
    )

    y = header_h
    for name, strip in rows:
        bbox = label_font.getbbox(name)
        text_h = bbox[3] - bbox[1]
        draw.text(
            (pad, y + (strip_h - text_h) // 2 - bbox[1]),
            name,
            font=label_font,
            fill=(55, 65, 81),
        )
        x = pad + name_col_w + gutter
        # Subtle border simulating laminated tape edge against the light card.
        draw.rectangle(
            [x - 1, y - 1, x + strip.width, y + strip.height],
            outline=(180, 186, 196),
            width=1,
        )
        canvas.paste(strip, (x, y))
        y += strip_h + row_gap

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()
