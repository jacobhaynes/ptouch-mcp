"""Getting a built label onto tape.

Three backends: USB, network (port 9100), and a dry run that writes PNGs and
prints nothing. They share one small interface so the service does not care which
is in use.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from ptouch import (
    ConnectionNetwork,
    ConnectionUSB,
    LabelPrinter,
    PrinterConnectionError,
    PrinterNetworkError,
    PrinterNotFoundError,
    PrinterPermissionError,
    PrinterTimeoutError,
    PrinterWriteError,
)

from .config import Config
from .labels import BuiltLabel, build, resolve_model, supported_tape_mm

log = logging.getLogger(__name__)

# Everything the library can raise that means "the print did not happen".
PTOUCH_ERRORS = (
    PrinterConnectionError,
    PrinterNotFoundError,
    PrinterPermissionError,
    PrinterTimeoutError,
    PrinterWriteError,
)


def _true_high_res(base: type[LabelPrinter]) -> type[LabelPrinter]:
    """A printer class that prints at its high feed resolution, for real.

    The library's own `high_resolution` flag duplicates every raster column and
    doubles the line count, which sets the mode bit but produces output identical
    to the base resolution -- no extra detail. To actually use the finer feed we
    hand it a genuinely 2x-wide raster, which means the mode bit has to be forced
    on here rather than asked for at print time.
    """

    class HighRes(base):  # type: ignore[valid-type,misc]
        def _cmd_advanced_mode_settings(self, **kw):
            kw["high_resolution"] = True
            return super()._cmd_advanced_mode_settings(**kw)

    HighRes.__name__ = f"{base.__name__}HighRes"
    HighRes.__qualname__ = HighRes.__name__
    return HighRes


class PrinterError(RuntimeError):
    """The print could not be carried out. The message is safe to show a user."""


@dataclass
class Status:
    connected: bool
    model: str
    transport: str
    tape_mm: float
    supported_tape_mm: list[float] = field(default_factory=list)
    busy: bool = False
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "connected": self.connected,
            "model": self.model,
            "transport": self.transport,
            "tape_mm": self.tape_mm,
            "supported_tape_mm": self.supported_tape_mm,
            "busy": self.busy,
            "detail": self.detail,
        }


@dataclass
class PrintResult:
    copies: int
    tape_mm: float
    width_px: int
    size_mm: tuple[float, float]
    files: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        out = {
            "copies": self.copies,
            "tape_mm": self.tape_mm,
            "width_px": self.width_px,
            "size_mm": [round(self.size_mm[0], 1), round(self.size_mm[1], 1)],
        }
        if self.files:
            out["files"] = self.files
        return out


class Backend:
    """Common behaviour: build the label, then hand it to the transport."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.model = resolve_model(cfg.model)
        self.transport = "none"
        # 2x only along the tape: across it the resolution is the print head's,
        # which does not change.
        self.x_scale = 2 if cfg.high_res and self.model.RESOLUTION_DPI_HIGH else 1
        self.print_model = _true_high_res(self.model) if self.x_scale > 1 else self.model

    @property
    def half_cut(self) -> bool:
        """Whether to half-cut: cut the label but leave the backing paper intact.

        Unset means follow the printer's capability. Asking for it on a printer
        that cannot do it is harmless -- the PT-P710BT simply ignores the command
        -- but it would silently give one long uncut strip, so do not.
        """
        if self.cfg.half_cut is None:
            return bool(self.model.SUPPORTS_HALF_CUT)
        return self.cfg.half_cut and bool(self.model.SUPPORTS_HALF_CUT)

    @property
    def supported_tape_mm(self) -> list[float]:
        return supported_tape_mm(self.model)

    def build(self, text: str, tape_mm: float | None, align: str = "center") -> BuiltLabel:
        return build(
            text,
            tape_mm if tape_mm is not None else self.cfg.tape_mm,
            self.model,
            align=align,
            font=self.cfg.font or None,
            x_scale=self.x_scale,
        )

    def status(self) -> Status:  # pragma: no cover - overridden
        raise NotImplementedError

    def emit(self, built: BuiltLabel, copies: int, another) -> list[str]:  # pragma: no cover
        """Send `copies` of `built`. `another()` builds a further identical label."""
        raise NotImplementedError

    def print(self, text: str, copies: int, tape_mm: float | None, align: str) -> PrintResult:
        built = self.build(text, tape_mm, align)
        files = self.emit(built, copies, lambda: self.build(text, tape_mm, align))
        log.info(
            "printed %d copy/copies of %r on %smm tape via %s",
            copies, text, built.tape_mm, self.transport,
        )
        return PrintResult(
            copies=copies,
            tape_mm=built.tape_mm,
            width_px=built.label.image.width,
            size_mm=built.size_mm,
            files=files,
        )


_DRY_RUN_SEQ = itertools.count(1)


class DryBackend(Backend):
    """Writes what would have been printed. Touches no hardware."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.transport = "dry"
        self.out_dir = Path(cfg.dry_run_dir)

    def status(self) -> Status:
        return Status(
            connected=True,
            model=self.cfg.model,
            transport="dry",
            tape_mm=self.cfg.tape_mm,
            supported_tape_mm=self.supported_tape_mm,
            detail=f"dry run; nothing is printed. PNGs are written to {self.out_dir}",
        )

    def emit(self, built: BuiltLabel, copies: int, another) -> list[str]:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # A second-resolution stamp alone collides: two callers in the same second
        # overwrite each other, and the first response then names a file holding
        # someone else's label.
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{next(_DRY_RUN_SEQ):04d}"
        png = built.png()
        files = []
        for n in range(1, copies + 1):
            path = self.out_dir / f"label-{stamp}-{n:02d}.png"
            path.write_bytes(png)
            files.append(str(path))
        return files


class HardwareBackend(Backend):
    """Prints for real, over USB or over the network."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(cfg)
        self.transport = cfg.transport
        # The printer accepts one session at a time, and FastAPI runs these sync
        # endpoints in a thread pool, so two callers really can arrive at once.
        self._lock = threading.Lock()

    def _new_connection(self):
        if self.cfg.transport == "network":
            if not self.cfg.host:
                raise PrinterError("PTOUCH_HOST_ADDR must be set when PTOUCH_TRANSPORT=network")
            return ConnectionNetwork(
                self.cfg.host, port=self.cfg.network_port, timeout=self.cfg.connect_timeout
            ), f"{self.cfg.host}:{self.cfg.network_port}"
        return ConnectionUSB(), "USB"

    def _connect(self, retries: int | None = None) -> tuple[LabelPrinter, object]:
        """Open a connection, retrying a busy printer.

        These printers accept exactly one session at a time. A job that just
        finished, or P-touch Editor sitting open on someone's desktop, holds the
        socket and every other attempt *times out*. That is transient, so retry.

        A refusal, a DNS failure or no route is a different thing entirely: the
        printer is off, asleep or not at that address. Retrying cannot help, and
        the retry schedule turned a dead printer into a 13-second wait while
        advising the user to go looking for a competing print job.

        Constructing the printer is also what opens the connection -- LabelPrinter's
        __init__ calls connect() and writes the initialisation commands -- so it has
        to happen inside the try, and must not be followed by a second connect().
        """
        attempts = max(1, self.cfg.connect_retries if retries is None else retries)
        delay, last = 0.5, None
        for attempt in range(1, attempts + 1):
            conn, where = self._new_connection()
            try:
                return self.print_model(conn), conn
            except PrinterPermissionError as exc:
                conn.close()
                raise PrinterError(
                    f"{exc} On Linux, run the container with /dev/bus/usb mounted. "
                    "On macOS the kernel claims printer-class devices and libusb "
                    "cannot take them -- use PTOUCH_BACKEND=dry there."
                ) from exc
            except PrinterNetworkError as exc:
                conn.close()
                raise PrinterError(
                    f"cannot reach the printer on {where}: {exc}. It is most likely "
                    "powered off or asleep -- these printers have an auto power-off "
                    "timer, settable in Brother's Printer Setting Tool -- or the "
                    "address has changed."
                ) from exc
            except PTOUCH_ERRORS as exc:
                conn.close()
                last = exc
                if attempt < attempts:
                    log.info(
                        "printer busy on %s (attempt %d/%d): %s; retrying in %.1fs",
                        where, attempt, attempts, exc, delay,
                    )
                    time.sleep(delay)
                    delay *= 2
        raise PrinterError(
            f"cannot reach the printer on {where} after {attempts} "
            f"attempts: {last}. These printers accept one connection at a time -- "
            "check nothing else (P-touch Editor, another print job) is holding it."
        )

    def _status(self, connected: bool, detail: str, busy: bool = False) -> Status:
        return Status(
            connected=connected,
            model=self.cfg.model,
            transport=self.transport,
            tape_mm=self.cfg.tape_mm,
            supported_tape_mm=self.supported_tape_mm,
            busy=busy,
            detail=detail,
        )

    def status(self) -> Status:
        """Report reachability without competing with a job for the socket.

        A status check during a print used to lose the race for the printer's
        single session, retry through its whole backoff, and then report the
        printer unreachable -- so anything polling this flapped to unavailable
        every time a label printed. If a job holds the lock, say so instead.
        """
        if not self._lock.acquire(blocking=False):
            return self._status(True, "printing", busy=True)
        try:
            # A probe, not a job: fail fast rather than working through the full
            # retry schedule while someone waits on an HTTP response.
            printer, conn = self._connect(retries=1)
        except PrinterError as exc:
            return self._status(False, str(exc))
        finally:
            self._lock.release()
        try:
            return self._status(True, "printer reachable")
        finally:
            conn.close()

    def emit(self, built: BuiltLabel, copies: int, another) -> list[str]:
        with self._lock:
            return self._emit_locked(built, copies, another)

    def _emit_locked(self, built: BuiltLabel, copies: int, another) -> list[str]:
        printer, conn = self._connect()
        try:
            if self.cfg.precut:
                # Eject the ~24mm of tape sitting between the print head and the
                # cutter, so the label starts at a clean edge instead of carrying a
                # long blank leader. This is what Brother's own driver does; the
                # cost is one small scrap per job.
                printer.precut(built.tape_cls())
            if copies == 1:
                printer.print(
                    built.label,
                    margin_mm=self.cfg.margin_mm * self.x_scale,
                    half_cut=self.half_cut,
                )
            else:
                # A fresh label object per copy -- print_multi prepares each one.
                # Half cut leaves the backing paper continuous, so the labels stay
                # on one strip and peel off individually. The PT-P710BT ignores the
                # command and needs full cuts to separate them at all.
                labels = [built.label] + [another().label for _ in range(copies - 1)]
                printer.print_multi(
                    labels,
                    margin_mm=self.cfg.margin_mm * self.x_scale,
                    half_cut=self.half_cut,
                )
        except PTOUCH_ERRORS as exc:
            raise PrinterError(f"printing failed: {exc}") from exc
        finally:
            conn.close()
        return []


def make_backend(cfg: Config) -> Backend:
    return DryBackend(cfg) if cfg.backend == "dry" else HardwareBackend(cfg)
