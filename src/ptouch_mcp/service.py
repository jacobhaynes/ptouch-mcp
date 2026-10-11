"""HTTP API and MCP server.

One FastAPI app serves both: plain REST for Home Assistant's `rest_command`, and a
Streamable HTTP MCP endpoint at /mcp for Claude and other MCP clients.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from mcp.server.mcpserver import MCPServer, Image as MCPImage
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from .config import Config
from .labels import LabelError
from .printer import PrinterError, make_backend

log = logging.getLogger(__name__)

cfg = Config.from_env()
backend = make_backend(cfg)


class LabelRequest(BaseModel):
    text: str = Field(min_length=1)
    copies: int = 1
    tape_mm: float | None = None
    align: str = "center"


def _validate(text: str, copies: int) -> None:
    if len(text) > cfg.max_text:
        raise LabelError(f"text must be {cfg.max_text} characters or fewer")
    if copies < 1:
        raise LabelError("copies must be at least 1")
    if copies > cfg.max_copies:
        raise LabelError(f"copies must be {cfg.max_copies} or fewer (asked for {copies})")


def do_print(text: str, copies: int = 1, tape_mm: float | None = None, align: str = "center") -> dict:
    _validate(text, copies)
    result = backend.print(text, copies=copies, tape_mm=tape_mm, align=align)
    return {**result.as_dict(), "text": text}


def do_render(text: str, tape_mm: float | None = None, align: str = "center"):
    _validate(text, 1)
    built = backend.build(text, tape_mm, align)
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
    }
    return built.png(), meta


# --- MCP ------------------------------------------------------------------
# Keep these descriptions short. An MCP client resends every tool's schema on every
# request, so verbose tool definitions are a tax on each utterance -- which adds up
# fast on a voice assistant.

mcp = MCPServer("ptouch", version="0.1.0")


@mcp.tool()
def print_label(text: str, copies: int = 1, tape_mm: float | None = None) -> dict:
    """Print a label on the Brother P-touch. Newlines make multiple lines."""
    try:
        return do_print(text, copies=copies, tape_mm=tape_mm)
    except (LabelError, PrinterError) as exc:
        return {"error": str(exc)}


@mcp.tool()
def preview_label(text: str, tape_mm: float | None = None) -> MCPImage | dict:
    """Show what a label would look like without printing it."""
    try:
        png, _ = do_render(text, tape_mm=tape_mm)
    except (LabelError, PrinterError) as exc:
        return {"error": str(exc)}
    return MCPImage(data=png, format="png")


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
        return do_print(req.text, copies=req.copies, tape_mm=req.tape_mm, align=req.align)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PrinterError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/preview")
def preview_endpoint(req: LabelRequest) -> Response:
    """PNG of the label. Metadata rides along in X-Label-* headers."""
    try:
        png, meta = do_render(req.text, tape_mm=req.tape_mm, align=req.align)
    except LabelError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=png,
        media_type="image/png",
        headers={
            "X-Label-Tape-Mm": str(meta["tape_mm"]),
            "X-Label-Size-Px": f"{meta['width_px']}x{meta['height_px']}",
            "X-Label-Dpi": f"{meta['dpi'][0]}x{meta['dpi'][1]}",
            "X-Label-Size-Mm": f"{meta['size_mm'][0]}x{meta['size_mm'][1]}",
        },
    )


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
