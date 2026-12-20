# ptouch-mcp

[![CI](https://github.com/jacobhaynes/ptouch-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/jacobhaynes/ptouch-mcp/actions/workflows/ci.yml)

Print labels on a Brother P-touch tape printer by asking for them.

```
"print a label that says Bolts & Fasteners"
"print 2 of these for my boxes"
```

A small container that exposes one P-touch printer over **HTTP** and over **MCP**
(Streamable HTTP), so an LLM assistant, a Home Assistant automation, or `curl` can all
drive it.

Text is rendered with Pillow and sent to the printer by the
[`ptouch`](https://github.com/nbuchwitz/ptouch) library over USB or raw TCP. No CUPS, no
Brother driver, no print queue.

> **Verified on hardware.** Printing, cutting, fonts and 360 dpi output are confirmed
> on a **PT-P750W over the network**, deployed as a container and driven both over
> HTTP and over MCP. The **USB** path is exercised by the code but has not been
> confirmed against a physical printer — macOS will not let libusb claim a
> printer-class device, so it needs a Linux host to test.

## What it does

- Sizes the type automatically to fill the tape — one line prints tall, three lines
  print small, the way the handheld units behave.
- Renders a **preview** so you can look at a label before spending tape.
- Prints a **batch of different labels in one run**, cut apart, without the ~24mm tape
  offcut that every separate job otherwise costs. See [Batches](#batches).
- Precuts the dead tape between the print head and the cutter, so labels do not come
  out with a long blank leader.
- Defaults to **Helsinki**, P-touch's own typeface, when P-touch Editor is installed;
  otherwise Nimbus Sans, a free Helvetica-metric equivalent.
- Optionally prints at **360 dpi** along the tape, which halves the staircase on
  curves without changing the label's size.

## About 360 dpi

`ptouch`'s own `high_resolution` flag duplicates every raster column and doubles the
line count. That sets the printer's high-resolution mode bit but yields output
identical to 180 dpi -- it preserves the geometry rather than adding detail.

With `PTOUCH_HIGH_RES=1` this sends a genuinely 2x-wide raster instead: type is laid
out at double scale and squeezed back vertically, so glyphs keep their proportions
and gain horizontal resolution. Across the tape nothing changes -- that axis is the
print head's 128 pins either way.

Verified on a PT-P750W. Off by default, since it overrides library behaviour that
other models have not been tested against.
- Sizes to the printer's real **print pin count**, not the nominal tape width. On a
  PT-P710BT, 12 mm tape prints 70 dots tall, not 76 — the edge pins do not fire.

## Quick start

```bash
docker compose up -d
curl -X POST localhost:8080/print -H 'Content-Type: application/json' \
     -d '{"text": "Garage", "copies": 2}'

# ...or a whole run at once
curl -X POST localhost:8080/print -H 'Content-Type: application/json' \
     -d '{"labels": ["Winter Gear", "Camping", {"text": "Tools", "copies": 2}]}'
```

With no printer attached, set `PTOUCH_BACKEND=dry` and every label is written to a PNG
instead of being printed. The whole stack runs that way — useful on a Mac, where Docker
cannot pass through USB at all.

## HTTP API

| Method | Path | Body / notes |
| --- | --- | --- |
| `POST` | `/print` | One label: `{"text": "...", "qr": "...", "copies": 1, "tape_mm": null, "align": "center"}` (either `text`, `qr`, or both) |
| | | A run: `{"labels": ["a", {"text": "b", "qr": "https://example.com"}, {"text": "c", "copies": 2}]}` — see [Batches](#batches). |
| `POST` | `/preview` | Same body. Returns `image/png`; prints nothing. |
| `GET` | `/preview` | Query params: `text`, `qr`, `tape_mm`, `align`, `font`. Returns `image/png`. |
| `GET` | `/status` | Printer reachable, model, tape widths it accepts, and whether a job is in flight (`busy`). |
| `GET` | `/healthz` | Liveness. |

`text` may contain newlines for multi-line labels. `qr` renders any string (1–512 chars)
as a crisp unantialiased QR code, alone or to the left of `text`. High-res (`x_scale=2`)
feeds scale module widths by 2x so printed QR codes stay square. Give either single-label
fields (`text`/`qr`) or `labels`, not both. Every label in a run shares the request's
`tape_mm` and `align`.

The response reports `tape_used_mm` and `tape_saved_mm` so the saving is visible.
Both are estimates: they count the leaders a run avoids, and ignore the few millimetres
of margin left at each boundary.

```json
{"copies": 3, "tape_mm": 12, "tape_used_mm": 163.6, "tape_saved_mm": 48.0,
 "labels": [{"text": "Winter Gear", "copies": 1, "size_mm": [40.6, 9.9]}, ...]}
```

A single label keeps the response it has always had — `width_px`, `size_mm`, `text` —
so existing callers do not need changing.

## Batches

Sending labels one at a time is expensive in tape, and not because of the printing. The
full cutter sits about **24mm downstream of the print head**, and the printer cannot
print on tape that has already gone past the head. So every separate job begins by
feeding that stretch through and cutting it off as a scrap (or, with `PTOUCH_PRECUT=0`,
leaving it attached as a blank nose on the label). Ten labels, ten jobs, ten offcuts:
roughly **24cm of tape in the bin** before a single character is printed.

A run sent as one request avoids that. Every label but the last goes to the printer
with *print, do not feed*, so the tape never travels back to the cutter mid-run, and
each boundary carries the **half cut** bit. Only the last label feeds out and
full-cuts.

Measured on a PT-P750W with 12mm TZe tape: the labels came apart as separate pieces,
and the blank between them was small — the 2mm margin at each label's end, not a
leader. That is the saving. Exactly how a given model treats the boundary (scored and
peelable, or cut right through) is firmware's business; what the run avoids either way
is the 24mm of dead tape per label.

On a printer with no half cutter (the PT-P710BT) the trick is not available: a chained
run there would be one long strip with no way to separate it, so those models fall back
to a feed-and-cut per label and pay the offcut each time. `tape_saved_mm` reports `0`
and the labels are still correct.

A run is capped at `PTOUCH_MAX_LABELS` (50) labels, copies included. Everything is
rendered before any tape moves, so a label that cannot be built — too many lines for the
tape, a missing font — fails the request without wasting a millimetre.

## MCP

Streamable HTTP at **`/mcp`**, four tools: `print_label`, `print_labels` (a run, as
above), `preview_label` and `printer_status`.

```bash
claude mcp add --transport http ptouch http://your-server:8080/mcp
```

The tool schemas total **under 400 tokens**. That matters more than it looks: an MCP
client resends every tool's schema on every request, so a chatty server is a per-message
tax. Wired into a voice assistant, this will not be the expensive part.

## Home Assistant

Expose it to Assist — and so to a voice satellite — with a `rest_command` and a script:

```yaml
rest_command:
  print_label:
    url: "http://your-server:8080/print"
    method: POST
    content_type: "application/json"
    payload: '{"text": "{{ text }}", "copies": {{ copies | default(1) | int }}}'

script:
  print_label:
    alias: Print a label
    fields:
      text:   { description: "The text to print on the label", example: "Garage" }
      copies: { description: "How many copies", example: 2, selector: { number: { min: 1, max: 20 } } }
    sequence:
      - action: rest_command.print_label
        data:
          text: "{{ text }}"
          copies: "{{ copies | default(1) }}"
```

Expose the script under **Settings → Voice assistants → Expose**. Nothing is exposed by
default, which is the usual reason a working setup says it cannot find something.

## Configuration

All via environment; see [`.env.example`](.env.example).

| Variable | Default | Meaning |
| --- | --- | --- |
| `PTOUCH_BACKEND` | `hardware` | `hardware` prints; `dry` writes a PNG and prints nothing. |
| `PTOUCH_TRANSPORT` | `usb` | `usb`, or `network` for raw port 9100. |
| `PTOUCH_MODEL` | `PT-P710BT` | See supported printers below. |
| `PTOUCH_HOST_ADDR` | — | Printer address, for `network` transport. |
| `PTOUCH_TAPE_MM` | `24` | Tape width assumed when a request omits one. |
| `PTOUCH_MARGIN_MM` | `2` | Blank tape before and after each label. |
| `PTOUCH_PRECUT` | `1` | Eject the dead tape between head and cutter first, so labels have no blank leader. |
| `PTOUCH_HIGH_RES` | `0` | Print at 360 dpi along the tape instead of 180. Same size, visibly smoother curves. |
| `PTOUCH_HALF_CUT` | printer default | Cut the label but not the backing, so labels peel off one strip. |
| `PTOUCH_FONT` | — | Font path, or an alias: `helsinki`, `helsinki-narrow`, … |
| `PTOUCH_CONNECT_RETRIES` | `4` | These printers take one session at a time; a busy socket is transient. |
| `PTOUCH_ALLOWED_HOSTS` | `*` | Host headers the MCP endpoint accepts. The SDK otherwise allows only localhost. |

`/status` never competes with a print for the printer's single session: while a job
is running it answers `busy: true` immediately rather than timing out and claiming
the printer is unreachable. Poll it as often as you like.
| `PTOUCH_MAX_COPIES` | `20` | Ceiling on the copies of any one label. |
| `PTOUCH_MAX_LABELS` | `50` | Ceiling on the labels in one run, copies included. |
| `PTOUCH_MAX_TEXT` | `200` | Ceiling on label text length. |
| `PTOUCH_PORT` | `8080` | Listen port. |

## Supported printers

`PT-P710BT`, `PT-E550W`, `PT-P750W`, `PT-P900`, `PT-P900W`, `PT-P910BT`, `PT-P950NW` —
whatever the underlying library supports. Tape widths come from each printer's own pin
configuration, so asking for a width a given model cannot take is rejected with the list
it can.

## USB access

The compose file hands in the USB bus rather than a fixed device node:

```yaml
volumes:
  - /dev/bus/usb:/dev/bus/usb
device_cgroup_rules:
  - 'c 189:* rmw'
```

This survives unplugging and replugging the printer, which a `devices:` entry does not —
the node is recreated with a new number and the old mapping goes stale. It also avoids
needing a udev rule on the host, which matters if you cannot get root
non-interactively.

**Docker Desktop on macOS and Windows cannot pass through USB.** On macOS the kernel
also claims printer-class devices, so libusb cannot take them even outside a container.
Run this on Linux, or run it in dry mode.

## A note on the dependency pin

`ptouch` is pinned to a git commit rather than a PyPI version. PT-P710BT support is on
the library's `main` branch but is not in the 1.1.0 release from February 2026. Move to
a released version once one ships with `PTP710BT`.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
PTOUCH_BACKEND=dry .venv/bin/python -m pytest
PTOUCH_BACKEND=dry .venv/bin/python -m ptouch_mcp
```

## Prior art

- [nbuchwitz/ptouch](https://github.com/nbuchwitz/ptouch) — the Python library doing the
  actual printing here.
- [`ptouch-print`](https://dominic.familie-radermacher.ch/projekte/ptouch-print/) —
  Dominic Radermacher's C utility, the long-standing Linux option.
- [JesperKock/ptouch-print-service](https://github.com/JesperKock/ptouch-print-service) —
  a Go HTTP wrapper around that binary.
- [robby-cornelissen/pt-p710bt-label-maker](https://github.com/robby-cornelissen/pt-p710bt-label-maker) —
  a PT-P710BT driver in Python, including the Bluetooth path.
- [danielrosehill/Label-Printing-Resources](https://github.com/danielrosehill/Label-Printing-Resources) —
  a broad index of label-printer tooling on Linux.

## License

MIT
