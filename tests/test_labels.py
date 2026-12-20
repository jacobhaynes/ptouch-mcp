import pytest

from ptouch_mcp.labels import LabelError, build, resolve_model, supported_tape_mm

P710 = resolve_model("PT-P710BT")


def test_supported_tapes_match_the_printers_pin_configs():
    assert supported_tape_mm(P710) == [3.5, 6, 9, 12, 18, 24]


@pytest.mark.parametrize(
    "tape_mm,pins", [(3.5, 24), (6, 32), (9, 50), (12, 70), (18, 112), (24, 128)]
)
def test_label_height_is_the_printable_pin_count(tape_mm, pins):
    """Not the tape width in dots -- the edge pins do not print."""
    built = build("Test", tape_mm, P710)
    assert built.print_pins == pins
    assert built.label.image.height == pins


def test_longer_text_is_wider():
    assert build("ABCDEFGHIJ", 24, P710).label.image.width > build("AB", 24, P710).label.image.width


def test_multiline_stays_within_the_tape():
    assert build("one\ntwo\nthree", 24, P710).label.image.height == 128


def test_rejects_tape_the_printer_cannot_take():
    with pytest.raises(LabelError, match="does not support 36mm"):
        build("x", 36, P710)


def test_rejects_unknown_tape_width():
    with pytest.raises(LabelError, match="unknown tape width"):
        build("x", 15, P710)


def test_rejects_empty_text():
    with pytest.raises(LabelError, match="empty"):
        build("   ", 24, P710)


def test_rejects_unknown_model():
    with pytest.raises(LabelError, match="unknown printer model"):
        resolve_model("PT-NOPE")


def test_rejects_bad_alignment():
    with pytest.raises(LabelError, match="align must be one of"):
        build("x", 24, P710, align="diagonal")


def test_size_mm_matches_180dpi():
    built = build("x", 24, P710)
    assert built.dpi == 180
    assert built.size_mm[1] == pytest.approx(128 * 25.4 / 180, abs=0.01)


def test_png_round_trips():
    assert build("Garage", 24, P710).png()[:8] == b"\x89PNG\r\n\x1a\n"


def test_ink_is_actually_drawn():
    darkest, _ = build("III", 24, P710).label.image.convert("L").getextrema()
    assert darkest == 0


def test_font_manifest_aliases_and_swatch(tmp_path):
    import json
    from pathlib import Path
    from ptouch_mcp.labels import (
        delete_font_alias,
        list_fonts,
        render_swatch,
        resolve_font,
        set_font_alias,
    )

    base_font = resolve_font(None)
    font_file = tmp_path / "CustomBold.ttf"
    font_file.write_bytes(Path(base_font).read_bytes())
    (tmp_path / "fonts.json").write_text(json.dumps({"bold": "CustomBold.ttf"}))

    assert resolve_font("bold", font_dir=tmp_path) == str(font_file)
    assert resolve_font("default", font_dir=tmp_path, default_font=str(font_file)) == str(font_file)

    # Request-supplied font specs must not traverse the filesystem.
    with pytest.raises(LabelError, match="not found"):
        resolve_font("/etc/hosts", font_dir=tmp_path)

    cache_dir = tmp_path / "cache"
    result = set_font_alias("pantry", "bold", font_dir=tmp_path, cache_dir=cache_dir)
    assert result["alias"] == "pantry"
    assert resolve_font("pantry", font_dir=tmp_path, cache_dir=cache_dir) == str(font_file)
    assert delete_font_alias("pantry", cache_dir=cache_dir) is True

    fonts = list_fonts(font_dir=tmp_path, default_font=str(font_file), cache_dir=cache_dir)
    assert any(f["name"] == "bold" and f["default"] is True for f in fonts)

    swatch_png = render_swatch(
        "Garage Bolts", 12, P710, font_dir=tmp_path, default_font=str(font_file), cache_dir=cache_dir
    )
    assert swatch_png[:8] == b"\x89PNG\r\n\x1a\n"


def test_qr_only_and_text_with_qr():
    from ptouch_mcp.labels import LEAD_IN_PX, render_qr

    payload = "https://example.com/item/12345"
    qr_only = build("", 12, P710, qr=payload)
    assert qr_only.image.height == 70
    assert set(qr_only.image.get_flattened_data()) == {0, 255}
    raw_qr = render_qr(payload, 70, x_scale=1)
    assert qr_only.image.width == raw_qr.width + 2 * LEAD_IN_PX

    with_text = build("Bin A", 12, P710, qr=payload)
    text_only = build("Bin A", 12, P710)
    assert with_text.image.height == 70
    assert with_text.image.width > qr_only.image.width
    assert with_text.image.width > text_only.image.width
    assert with_text.png()[:8] == b"\x89PNG\r\n\x1a\n"


def test_qr_x_scale_2_keeps_exact_geometric_square():
    from ptouch_mcp.labels import LEAD_IN_PX, render_qr

    payload = "https://example.com/q/abc"
    qr_1x = render_qr(payload, 70, x_scale=1)
    qr_2x = render_qr(payload, 70, x_scale=2)
    assert qr_2x.width == qr_1x.width * 2
    assert qr_2x.height == qr_1x.height == 70
    # Crisp 0/255 modules only -- never antialiased.
    assert set(qr_2x.get_flattened_data()) == {0, 255}

    # Physical mm width of the QR-only label (minus 2x scaled padding) matches 1x.
    b1 = build("", 12, P710, qr=payload, x_scale=1)
    b2 = build("", 12, P710, qr=payload, x_scale=2)
    assert b2.image.width == qr_2x.width + 2 * (LEAD_IN_PX * 2)
    assert b2.size_mm[0] == pytest.approx(b1.size_mm[0], abs=0.01)


def test_qr_too_dense_raises_label_error():
    with pytest.raises(LabelError, match="too dense"):
        build("", 3.5, P710, qr="https://example.com/a/very/long/payload")


def test_qr_falls_back_to_error_level_l_on_narrow_tape():
    import segno
    from ptouch_mcp.labels import EDGE_GUARD_PX, MIN_QR_MODULE_PX, render_qr

    payload = "https://example.com/" + "aB" * 80
    m_rows = len(list(segno.make(payload, error="m", micro=False).matrix_iter(scale=1, border=1)))
    l_rows = len(list(segno.make(payload, error="l", micro=False).matrix_iter(scale=1, border=1)))
    assert m_rows > l_rows
    height = l_rows * MIN_QR_MODULE_PX + 2 * EDGE_GUARD_PX
    img = render_qr(payload, height, x_scale=1)
    assert img.width == l_rows * MIN_QR_MODULE_PX
    assert set(img.get_flattened_data()) == {0, 255}


def test_qr_refuses_single_dot_modules_on_narrow_tape():
    with pytest.raises(LabelError, match="too dense"):
        build("", 6, P710, qr="https://example.com/item/12345")


def test_rejects_empty_qr_string():
    with pytest.raises(LabelError, match="qr data is empty"):
        build("Hello", 12, P710, qr="   ")
