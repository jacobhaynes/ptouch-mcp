"""Turning text into a label sized for a particular printer and tape.

The `ptouch` library owns the hard parts -- per-printer pin configurations, the
raster format, the cut commands. This module is the thin layer above it: pick a
font, pick a tape, hand back something printable (and previewable).
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, replace
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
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


def _load_font_manifest(font_dir: str | Path | None) -> dict[str, str]:
    """Read optional alias -> filename mappings from `<font_dir>/fonts.json`."""
    if not font_dir:
        return {}
    root = Path(font_dir)
    manifest = root / "fonts.json"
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
        if not isinstance(alias, str) or not isinstance(target, str):
            continue
        p = Path(target)
        out[alias.strip().lower()] = str(p if p.is_absolute() else root / p)
    return out


def _font_registry(font_dir: str | Path | None = None) -> dict[str, str]:
    """Merge built-in aliases, optional fonts.json entries, and font files on disk."""
    registry: dict[str, str] = {}
    for name, path in FONT_ALIASES.items():
        if Path(path).is_file():
            registry[name.lower()] = path
    if font_dir:
        root = Path(font_dir)
        for name, path in _load_font_manifest(root).items():
            if Path(path).is_file():
                registry[name] = path
        if root.is_dir():
            for entry in sorted(root.iterdir()):
                if entry.is_file() and entry.suffix.lower() in {".ttf", ".otf"}:
                    registry.setdefault(entry.stem.lower(), str(entry))
    return registry


def list_fonts(
    font_dir: str | Path | None = None,
    default_font: str | None = None,
) -> list[dict[str, str | bool]]:
    """Return available font aliases without leaking missing system entries."""
    registry = _font_registry(font_dir)
    default_path = resolve_font(None, font_dir=font_dir, default_font=default_font)
    default_resolved = str(Path(default_path).resolve())
    items: list[dict[str, str | bool]] = []
    for name, path in registry.items():
        resolved = str(Path(path).resolve())
        items.append(
            {
                "name": name,
                "file": Path(path).name,
                "default": resolved == default_resolved,
            }
        )
    if not items:
        items.append(
            {
                "name": "default",
                "file": Path(default_path).name,
                "default": True,
            }
        )
    return items


def resolve_font(
    spec: str | None,
    font_dir: str | Path | None = None,
    default_font: str | None = None,
) -> str:
    """Turn a font alias, filename, or path into a usable font file path."""
    wanted = spec.strip() if spec else ""
    if wanted.lower() == "default":
        wanted = ""
    if not wanted and default_font:
        wanted = default_font.strip()

    if wanted:
        key = wanted.lower()
        registry = _font_registry(font_dir)
        if key in registry:
            return registry[key]
        if key in FONT_ALIASES:
            path = FONT_ALIASES[key]
        elif font_dir and not Path(wanted).is_absolute() and (Path(font_dir) / wanted).is_file():
            path = str(Path(font_dir) / wanted)
        else:
            path = wanted
        if not Path(path).is_file():
            known = ", ".join(sorted(registry or FONT_ALIASES))
            raise LabelError(f"font {wanted!r} not found (looked at {path}). Aliases: {known}")
        return path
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
        font = ImageFont.truetype(font_path, size)
        ascent, _ = font.getmetrics()
        advance = sum(font.getmetrics())            # natural line height
        boxes = [font.getbbox(ln) for ln in lines]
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
) -> BuiltLabel:
    """Render `text` for `tape_mm` tape on `model`.

    Height comes from the printer's own pin configuration for that tape -- the
    printable dot count, which is narrower than the tape itself because the edge
    pins are unused.
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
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
    image = render_text(
        lines,
        config.print_pins,
        resolve_font(font, font_dir=font_dir, default_font=default_font),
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
    )


def render_swatch(
    text: str,
    tape_mm: float,
    model: type[LabelPrinter],
    font_dir: str | Path | None = None,
    default_font: str | None = None,
    x_scale: int = 1,
) -> bytes:
    """Render a specimen PNG showing every available font as a 1-bit label preview."""
    fonts = list_fonts(font_dir=font_dir, default_font=default_font)
    # Deduplicate rows that point to the exact same font file while keeping the
    # friendliest alias name first (prefer "default" or manifest aliases over stem).
    seen_files: dict[str, dict[str, str | bool]] = {}
    for entry in fonts:
        fname = str(entry["file"])
        if fname not in seen_files:
            seen_files[fname] = entry
        elif entry["default"] and not seen_files[fname]["default"]:
            seen_files[fname] = entry
    rows: list[tuple[str, Image.Image]] = []
    for entry in seen_files.values():
        name = str(entry["name"])
        built = build(
            text,
            tape_mm,
            model,
            align="left",
            font=name,
            x_scale=x_scale,
            font_dir=font_dir,
            default_font=default_font,
        )
        caption = f"{name} (default)" if entry["default"] and name != "default" else name
        strip = to_bitmap(built.image).convert("RGB")
        if x_scale > 1:
            # High-res feeds pack x_scale times as many dots along the tape; shrink
            # horizontally for the swatch so proportions match the printed label.
            strip = strip.resize((max(1, strip.width // x_scale), strip.height), Image.LANCZOS)
        rows.append((caption, strip))

    ui_font_path = resolve_font(None, font_dir=font_dir, default_font=default_font)
    title_font = ImageFont.truetype(ui_font_path, 22)
    label_font = ImageFont.truetype(ui_font_path, 18)

    pad = 24
    row_gap = 18
    gutter = 24
    header_h = 56
    name_col_w = max(180, max(label_font.getbbox(name)[2] for name, _ in rows) + 16)
    strip_max_w = max(img.width for _, img in rows)
    strip_h = rows[0][1].height

    canvas_w = pad * 2 + name_col_w + gutter + strip_max_w + 16
    canvas_h = header_h + pad + len(rows) * (strip_h + row_gap) - row_gap + pad
    canvas = Image.new("RGB", (canvas_w, canvas_h), (244, 245, 247))
    draw = ImageDraw.Draw(canvas)

    draw.text(
        (pad, 18),
        f"P-touch Font Swatch  ·  {tape_mm:g} mm tape  ·  {model.__name__}  ·  1-bit preview",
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
