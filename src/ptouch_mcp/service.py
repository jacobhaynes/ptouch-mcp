"""HTTP API and MCP server.

One FastAPI app serves both: plain REST for Home Assistant's `rest_command`, and a
Streamable HTTP MCP endpoint at /mcp for Claude and other MCP clients.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from mcp.server.mcpserver import MCPServer, Image as MCPImage
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field, ValidationError, model_validator

from .config import Config
from .labels import LabelError
from .printer import LabelJob, PrinterError, make_backend

log = logging.getLogger(__name__)

cfg = Config.from_env()
backend = make_backend(cfg)


class LabelItem(BaseModel):
    text: str | None = None
    qr: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    copies: int = 1

    @model_validator(mode="after")
    def _text_or_qr(self) -> "LabelItem":
        if (self.text is None or self.text == "") and self.qr is None:
            raise ValueError('give "text", "qr", or both')
        return self


class LabelRequest(BaseModel):
    """One label, or a batch of them.

    `text` and/or `qr` is the single-label form. `labels` prints a run: a list
    of strings, or of {text?, qr?, copies?} objects when some need QR codes or
    multiple copies. Do not combine single-label fields with `labels`.
    """

    text: str | None = None
    qr: Annotated[str, Field(min_length=1, max_length=512)] | None = None
    labels: Annotated[
        list[Annotated[str, Field(min_length=1)] | LabelItem], Field(min_length=1)
    ] | None = None
    copies: int = 1
    tape_mm: float | None = None
    align: str = "center"
    font: str | None = None

    @model_validator(mode="after")
    def _one_or_the_other(self) -> "LabelRequest":
        has_single = self.text is not None or self.qr is not None
        if has_single == (self.labels is not None):
            raise ValueError('give either "text"/"qr" or "labels"')
        if has_single and (self.text is None or self.text == "") and self.qr is None:
            raise ValueError('give "text", "qr", or both')
        return self

    def jobs(self) -> list[LabelJob]:
        if self.labels is None:
            return [LabelJob(self.text or "", self.copies, qr=self.qr)]
        return [
            LabelJob(item, 1)
            if isinstance(item, str)
            else LabelJob(item.text or "", item.copies, qr=item.qr)
            for item in self.labels
        ]


def _validate(jobs: list[LabelJob]) -> None:
    if not jobs:
        raise LabelError("no labels given")
    for job in jobs:
        if len(job.text) > cfg.max_text:
            raise LabelError(f"text must be {cfg.max_text} characters or fewer")
        if job.qr is not None and len(job.qr) > 512:
            raise LabelError("qr must be 512 characters or fewer")
        if job.copies < 1:
            raise LabelError("copies must be at least 1")
        if job.copies > cfg.max_copies:
            raise LabelError(
                f"copies must be {cfg.max_copies} or fewer (asked for {job.copies})"
            )
    total = sum(job.copies for job in jobs)
    if total > cfg.max_labels:
        raise LabelError(
            f"a run is at most {cfg.max_labels} labels (asked for {total}). "
            "Split it across requests."
        )


def do_print(
    jobs: list[LabelJob],
    tape_mm: float | None = None,
    align: str = "center",
    font: str | None = None,
) -> dict:
    _validate(jobs)
    result = backend.print(jobs, tape_mm=tape_mm, align=align, font=font)
    out = result.as_dict()
    if len(jobs) == 1:
        out["text"] = jobs[0].text
        if jobs[0].qr is not None:
            out["qr"] = jobs[0].qr
    return out


def do_render(
    text: str = "",
    tape_mm: float | None = None,
    align: str = "center",
    font: str | None = None,
    qr: str | None = None,
):
    _validate([LabelJob(text, 1, qr=qr)])
    built = backend.build(text, tape_mm, align, font=font, qr=qr)
    w, h = built.size_mm
    meta = {
        "tape_mm": built.tape_mm,
        "width_px": built.label.image.width,
        "height_px": built.label.image.height,
        "size_mm": [round(w, 1), round(h, 1)],
        # Along the tape a high-resolution feed packs x_scale times as many dots
        # into the same millimetre, so the pixel and mm figures only agree once
        # the resolution of each axis is known.
        "dpi": [built.dpi * built.x_scale, built.dpi],
        "font": Path(built.font_file).name if built.font_file else "",
    }
    return built.png(), meta


# --- MCP ------------------------------------------------------------------
# Keep these descriptions short. An MCP client resends every tool's schema on every
# request, so verbose tool definitions are a tax on each utterance -- which adds up
# fast on a voice assistant.

mcp = MCPServer("ptouch", version="0.1.0")


@mcp.tool()
def print_label(
    text: str = "",
    copies: int = 1,
    tape_mm: float | None = None,
    font: str | None = None,
    qr: str | None = None,
) -> dict:
    """Print a label with text and/or a QR code. Newlines make multiple lines."""
    try:
        return do_print([LabelJob(text, copies, qr=qr)], tape_mm=tape_mm, font=font)
    except (LabelError, PrinterError) as exc:
        return {"error": str(exc)}


@mcp.tool()
def print_labels(
    texts: list[str] | None = None,
    tape_mm: float | None = None,
    font: str | None = None,
    items: list[dict] | None = None,
) -> dict:
    """Print several labels as one run. Pass `texts` or `items` ({text?, qr?, copies?})."""
    try:
        if (texts is None) == (items is None):
            raise LabelError('give either "texts" or "items"')
        if items is not None:
            jobs = []
            for raw in items:
                try:
                    item = LabelItem.model_validate(raw)
                except ValidationError as exc:
                    msg = exc.errors()[0]["msg"] if exc.errors() else str(exc)
                    raise LabelError(msg) from exc
                jobs.append(LabelJob(item.text or "", item.copies, qr=item.qr))
        else:
            jobs = [LabelJob(t, 1) for t in (texts or [])]
        return do_print(jobs, tape_mm=tape_mm, font=font)
    except (LabelError, PrinterError) as exc:
        return {"error": str(exc)}


@mcp.tool()
def preview_label(
    text: str = "",
    tape_mm: float | None = None,
    font: str | None = None,
    qr: str | None = None,
) -> MCPImage | dict:
    """Show what a text and/or QR label would look like without printing it."""
    try:
        png, _ = do_render(text, tape_mm=tape_mm, font=font, qr=qr)
    except (LabelError, PrinterError) as exc:
        return {"error": str(exc)}
    return MCPImage(data=png, format="png")


class FontAliasRequest(BaseModel):
    alias: str = Field(min_length=1, max_length=48)
    font: str = Field(min_length=1, max_length=80)
    weight: int | None = Field(default=None, ge=100, le=900)


@mcp.tool()
def list_fonts() -> dict:
    """List available label font aliases."""
    try:
        return {"fonts": backend.available_fonts()}
    except LabelError as exc:
        return {"error": str(exc)}


@mcp.tool()
def set_font_alias(alias: str, font: str, weight: int | None = None) -> dict:
    """Bind a friendly alias to a local font or Google Font (e.g. Lora, Montserrat)."""
    try:
        return backend.set_alias(alias, font, weight=weight)
    except LabelError as exc:
        return {"error": str(exc)}


@mcp.tool()
def delete_font_alias(alias: str) -> dict:
    """Remove a custom font alias."""
    try:
        removed = backend.delete_alias(alias)
        return {"alias": alias, "removed": removed}
    except LabelError as exc:
        return {"error": str(exc)}


@mcp.tool()
def printer_status() -> dict:
    """Whether the printer is reachable and what tape it expects."""
    return status()


# --- HTTP -----------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info(
        "ptouch-mcp starting: model=%s backend=%s transport=%s tape=%smm",
        cfg.model, cfg.backend, cfg.transport, cfg.tape_mm,
    )
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="ptouch-mcp", version="0.1.0", lifespan=lifespan)


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/status")
def status() -> dict:
    try:
        return backend.status().as_dict()
    except Exception as exc:  # noqa: BLE001 - this endpoint exists to report trouble
        log.exception("status check failed")
        return {
            "connected": False,
            "model": cfg.model,
            "transport": cfg.transport,
            "detail": f"{type(exc).__name__}: {exc}",
        }


@app.post("/print")
def print_endpoint(req: LabelRequest) -> dict:
    try:
        return do_print(req.jobs(), tape_mm=req.tape_mm, align=req.align, font=req.font)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PrinterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _preview_response(
    text: str = "",
    tape_mm: float | None = None,
    align: str = "center",
    font: str | None = None,
    qr: str | None = None,
) -> Response:
    try:
        png, meta = do_render(text, tape_mm=tape_mm, align=align, font=font, qr=qr)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    headers = {
        "X-Label-Tape-Mm": str(meta["tape_mm"]),
        "X-Label-Size-Px": f"{meta['width_px']}x{meta['height_px']}",
        "X-Label-Dpi": f"{meta['dpi'][0]}x{meta['dpi'][1]}",
        "X-Label-Size-Mm": f"{meta['size_mm'][0]}x{meta['size_mm'][1]}",
    }
    if meta["font"]:
        headers["X-Label-Font"] = meta["font"]
    return Response(
        content=png,
        media_type="image/png",
        headers=headers,
    )


@app.post("/preview")
def preview_endpoint(req: LabelRequest) -> Response:
    """PNG of the label. Metadata rides along in X-Label-* headers."""
    job = req.jobs()[0]
    return _preview_response(
        job.text, tape_mm=req.tape_mm, align=req.align, font=req.font, qr=job.qr
    )


@app.get("/preview")
def preview_get_endpoint(
    text: str = "",
    tape_mm: float | None = None,
    align: str = "center",
    font: str | None = None,
    qr: str | None = None,
) -> Response:
    """Browser-friendly PNG preview of a label without printing."""
    return _preview_response(text, tape_mm=tape_mm, align=align, font=font, qr=qr)


@app.get("/fonts")
def fonts_endpoint() -> dict:
    """Available font aliases discovered from PTOUCH_FONT_DIR and built-in defaults."""
    try:
        return {"fonts": backend.available_fonts()}
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/fonts/resolve")
def resolve_font_endpoint(font: str) -> dict:
    """Resolve and validate a font alias or Google Font name without printing."""
    try:
        return backend.resolve_font_info(font)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/fonts/swatch")
def fonts_swatch_endpoint(
    text: str = "Garage Bolts",
    tape_mm: float | None = None,
) -> Response:
    """PNG specimen sheet showing every available font as a 1-bit label preview."""
    try:
        _validate([LabelJob(text, 1)])
        png = backend.swatch(text=text, tape_mm=tape_mm)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(content=png, media_type="image/png")


@app.post("/fonts/alias")
def set_font_alias_endpoint(req: FontAliasRequest) -> dict:
    """Bind a custom alias to a local font or fetch it from Google Fonts."""
    try:
        return backend.set_alias(req.alias, req.font, weight=req.weight)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/fonts/alias/{alias}")
def delete_font_alias_endpoint(alias: str) -> dict:
    """Remove a custom user-defined font alias."""
    try:
        removed = backend.delete_alias(alias)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail=f"alias {alias!r} not found")
    return {"alias": alias, "removed": True}


# The SDK validates the Host header against 127.0.0.1 by default, as DNS-rebinding
# protection. That is right for a server a browser might reach, but this one is
# meant to be called across the LAN by Home Assistant and by Claude: left alone it
# answers 421 to every request that does not arrive on localhost. Allow the hosts
# the operator names, "*" meaning any.
_hosts = [h.strip() for h in cfg.allowed_hosts.split(",") if h.strip()]
_security = TransportSecuritySettings(
    enable_dns_rebinding_protection="*" not in _hosts,
    allowed_hosts=_hosts,
    allowed_origins=_hosts,
)

# stateless_http keeps each call self-contained -- no session to expire between a
# voice command now and the next one an hour later.
app.mount(
    "/mcp",
    mcp.streamable_http_app(
        streamable_http_path="/", stateless_http=True, transport_security=_security
    ),
)
