"""Runtime configuration, all of it from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _tri(name: str) -> bool | None:
    """Three-state flag: set true, set false, or unset (let the printer decide)."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _num(name: str, default: float, cast=float):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return cast(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    backend: str = "hardware"
    transport: str = "usb"
    model: str = "PT-P710BT"
    host: str = ""
    network_port: int = 9100
    tape_mm: float = 24
    margin_mm: float = 2.0
    precut: bool = True
    half_cut: bool | None = None
    high_res: bool = False
    connect_timeout: float = 5.0
    connect_retries: int = 4
    font: str = ""
    font_dir: str = "/fonts"
    font_cache_dir: str = "/font-cache"
    dry_run_dir: str = "/tmp/ptouch-mcp"
    max_copies: int = 20
    # Labels in one run, copies included. A chained run holds every page open on
    # the printer until the last one, so this is also a bound on how long a single
    # request can hold the connection.
    max_labels: int = 50
    max_text: int = 200
    allowed_hosts: str = "*"
    listen_host: str = "0.0.0.0"
    port: int = 8080

    @classmethod
    def from_env(cls) -> "Config":
        backend = os.environ.get("PTOUCH_BACKEND", cls.backend).strip().lower()
        if backend not in {"hardware", "dry"}:
            raise ValueError(f'PTOUCH_BACKEND must be "hardware" or "dry", got {backend!r}')
        transport = os.environ.get("PTOUCH_TRANSPORT", cls.transport).strip().lower()
        if transport not in {"usb", "network"}:
            raise ValueError(f'PTOUCH_TRANSPORT must be "usb" or "network", got {transport!r}')
        return cls(
            backend=backend,
            transport=transport,
            model=os.environ.get("PTOUCH_MODEL", cls.model),
            host=os.environ.get("PTOUCH_HOST_ADDR", cls.host),
            network_port=_num("PTOUCH_NETWORK_PORT", cls.network_port, int),
            tape_mm=_num("PTOUCH_TAPE_MM", cls.tape_mm),
            margin_mm=_num("PTOUCH_MARGIN_MM", cls.margin_mm),
            precut=os.environ.get("PTOUCH_PRECUT", "1").strip().lower()
            not in {"0", "false", "no", "off"},
            half_cut=_tri("PTOUCH_HALF_CUT"),
            high_res=os.environ.get("PTOUCH_HIGH_RES", "").strip().lower()
            in {"1", "true", "yes", "on"},
            connect_timeout=_num("PTOUCH_CONNECT_TIMEOUT", cls.connect_timeout),
            connect_retries=_num("PTOUCH_CONNECT_RETRIES", cls.connect_retries, int),
            font=os.environ.get("PTOUCH_FONT", cls.font),
            font_dir=os.environ.get("PTOUCH_FONT_DIR", "").strip() or cls.font_dir,
            font_cache_dir=os.environ.get("PTOUCH_FONT_CACHE_DIR", "").strip()
            or cls.font_cache_dir,
            dry_run_dir=os.environ.get("PTOUCH_DRY_RUN_DIR", cls.dry_run_dir),
            max_copies=_num("PTOUCH_MAX_COPIES", cls.max_copies, int),
            max_labels=_num("PTOUCH_MAX_LABELS", cls.max_labels, int),
            max_text=_num("PTOUCH_MAX_TEXT", cls.max_text, int),
            # Blank means "unset", not "allow nothing" -- an empty allowlist
            # would re-enable rebinding protection and 421 every MCP request.
            allowed_hosts=os.environ.get("PTOUCH_ALLOWED_HOSTS", "").strip()
            or cls.allowed_hosts,
            listen_host=os.environ.get("PTOUCH_LISTEN_HOST", cls.listen_host),
            port=_num("PTOUCH_PORT", cls.port, int),
        )
