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
from .labels import (
    BuiltLabel,
    LabelError,
    build,
    delete_font_alias,
    list_fonts,
    render_swatch,
    resolve_font,
    resolve_model,
    set_font_alias,
    supported_tape_mm,
)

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


# Tape between the print head and the full cutter. The printer cannot print on
# it, so every *separate* job starts by feeding it through and cutting it off as
# a scrap -- which is the whole reason to batch a run rather than send it label by
# label. Nominal for the 128-pin models; the library quotes the same figure.
LEADER_MM = 24.0


@dataclass(frozen=True)
class LabelJob:
    """One entry in a batch: what it says, optional QR payload, and copies."""

    text: str = ""
    copies: int = 1
    qr: str | None = None


@dataclass
class PrintResult:
    jobs: list[LabelJob]
    tape_mm: float
    builts: list[BuiltLabel] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    # Leader lengths wasted: one for the whole run when it chains, one per label
    # when it cannot. See Backend.leaders.
    leaders: int = 0
    margin_mm: float = 0.0

    @property
    def copies(self) -> int:
        """Physical labels produced, counting every copy."""
        return sum(job.copies for job in self.jobs)

    @property
    def printed_mm(self) -> float:
        """Tape the labels themselves take, their fed margins included."""
        return sum(
            (b.size_mm[0] + 2 * self.margin_mm) * job.copies
            for job, b in zip(self.jobs, self.builts)
        )

    @property
    def tape_used_mm(self) -> float:
        return self.printed_mm + self.leaders * LEADER_MM

    def as_dict(self) -> dict:
        labels = []
        for job, b in zip(self.jobs, self.builts):
            entry: dict = {
                "text": job.text,
                "copies": job.copies,
                "size_mm": [round(b.size_mm[0], 1), round(b.size_mm[1], 1)],
            }
            if job.qr is not None:
                entry["qr"] = job.qr
            labels.append(entry)
        out: dict = {
            "copies": self.copies,
            "tape_mm": self.tape_mm,
            "tape_used_mm": round(self.tape_used_mm, 1),
            # What the same labels would have cost one job at a time: every one of
            # them paying its own leader scrap instead of the batch paying one.
            "tape_saved_mm": round(
                max(0.0, (self.copies - self.leaders) * LEADER_MM), 1
            ),
        }
        if len(labels) == 1:
            # Fields the single-label API has always returned. Home Assistant and
            # the README read these, so a batch is additive rather than a rename.
            out["width_px"] = self.builts[0].label.image.width
            out["size_mm"] = labels[0]["size_mm"]
        else:
            out["labels"] = labels
        if self.builts and self.builts[0].font_file:
            out["font"] = Path(self.builts[0].font_file).name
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

    def build(
        self,
        text: str,
        tape_mm: float | None,
        align: str = "center",
        font: str | None = None,
        qr: str | None = None,
    ) -> BuiltLabel:
        return build(
            text,
            tape_mm if tape_mm is not None else self.cfg.tape_mm,
            self.model,
            align=align,
            font=font or self.cfg.font or None,
            x_scale=self.x_scale,
            font_dir=self.cfg.font_dir,
            default_font=self.cfg.font or None,
            cache_dir=self.cfg.font_cache_dir,
            qr=qr,
        )

    def available_fonts(self) -> list[dict[str, object]]:
        return list_fonts(
            font_dir=self.cfg.font_dir,
            default_font=self.cfg.font or None,
            cache_dir=self.cfg.font_cache_dir,
        )

    def resolve_font_info(self, font: str) -> dict[str, str]:
        resolved = resolve_font(
            font,
            font_dir=self.cfg.font_dir,
            default_font=self.cfg.font or None,
            cache_dir=self.cfg.font_cache_dir,
            allow_path=False,
        )
        return {"font": font, "file": Path(resolved).name}

    def set_alias(
        self, alias: str, font_name: str, weight: int | None = None
    ) -> dict[str, str | int | None]:
        return set_font_alias(
            alias,
            font_name,
            font_dir=self.cfg.font_dir,
            cache_dir=self.cfg.font_cache_dir,
            weight=weight,
        )

    def delete_alias(self, alias: str) -> bool:
        return delete_font_alias(alias, cache_dir=self.cfg.font_cache_dir)

    def swatch(self, text: str = "Garage Bolts", tape_mm: float | None = None) -> bytes:
        return render_swatch(
            text,
            tape_mm if tape_mm is not None else self.cfg.tape_mm,
            self.model,
            font_dir=self.cfg.font_dir,
            default_font=self.cfg.font or None,
            x_scale=self.x_scale,
            cache_dir=self.cfg.font_cache_dir,
        )

    @property
    def chains(self) -> bool:
        """Whether a run of labels can be printed as one continuous strip.

        Chaining is what makes a batch cheap: the tape never backs out to the
        cutter between labels, so the run pays one leader scrap instead of one per
        label. The boundaries are marked by half cuts, which happen at the print
        head -- so a printer without a half cutter cannot do it. On those, asking
        for it anyway would hand back one long strip with every label on it and no
        way to separate them, so they print label by label instead and pay the
        leader each time.
        """
        return self.half_cut

    def leaders(self, pages: int) -> int:
        """Leader lengths a run of `pages` labels wastes: one per cut-to-cut run.

        Whether `precut` is on only decides where that tape goes -- ejected as a
        scrap before the first label, or left attached as a blank nose on it. It
        is the same 24mm either way, so it is counted the same way.
        """
        return 1 if self.chains else pages

    def status(self) -> Status:  # pragma: no cover - overridden
        raise NotImplementedError

    def emit(self, pages: list[BuiltLabel]) -> tuple[list[str], int]:  # pragma: no cover
        """Print `pages` in order. Returns any files written and leaders spent."""
        raise NotImplementedError

    def print(
        self,
        jobs: list[LabelJob],
        tape_mm: float | None = None,
        align: str = "center",
        font: str | None = None,
    ) -> PrintResult:
        """Print a batch: each job's text, repeated for its copies, in order.

        Everything is rendered before any tape moves, so a label that cannot be
        built -- too many lines for the tape, a font that is missing -- fails the
        whole request instead of stopping the printer halfway through a run.
        """
        if not jobs:
            raise LabelError("nothing to print")
        builts = [
            self.build(job.text, tape_mm, align, font=font, qr=job.qr)
            for job in jobs
        ]

        # One page per physical label, sharing each job's rendered pixels.
        pages: list[BuiltLabel] = []
        for job, built in zip(jobs, builts):
            pages.append(built)
            pages.extend(built.again() for _ in range(job.copies - 1))

        files, leaders = self.emit(pages)
        font_name = Path(builts[0].font_file).name if builts[0].font_file else "none"
        log.info(
            "printed %d label(s) across %d job(s) on %smm tape (font=%s) via %s",
            len(pages), len(jobs), builts[0].tape_mm, font_name, self.transport,
        )
        return PrintResult(
            jobs=jobs,
            tape_mm=builts[0].tape_mm,
            builts=builts,
            files=files,
            leaders=leaders,
            margin_mm=self.cfg.margin_mm,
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

    def emit(self, pages: list[BuiltLabel]) -> tuple[list[str], int]:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        # A second-resolution stamp alone collides: two callers in the same second
        # overwrite each other, and the first response then names a file holding
        # someone else's label.
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{next(_DRY_RUN_SEQ):04d}"
        files = []
        for n, page in enumerate(pages, start=1):
            path = self.out_dir / f"label-{stamp}-{n:02d}.png"
            path.write_bytes(page.png())
            files.append(str(path))
        return files, self.leaders(len(pages))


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
            # retry schedule while someone waits on an HTTP response. Keep the lock
            # held through conn.close() so a print job cannot collide with it.
            try:
                _printer, conn = self._connect(retries=1)
            except PrinterError as exc:
                return self._status(False, str(exc))
            try:
                return self._status(True, "printer reachable")
            finally:
                conn.close()
        finally:
            self._lock.release()

    def emit(self, pages: list[BuiltLabel]) -> tuple[list[str], int]:
        with self._lock:
            return self._emit_locked(pages)

    def _emit_locked(self, pages: list[BuiltLabel]) -> tuple[list[str], int]:
        """Send a run of labels over one connection.

        Chained (the printer has a half cutter): the whole run is one continuous
        print. Every label but the last goes out with 0x0C -- print, do not feed --
        so the tape never travels back to the full cutter and no leader has to be
        made good afterwards. Each boundary carries the half-cut bit; the last label
        alone feeds and full-cuts. One leader for the run, however long it is.

        On a PT-P750W the labels came apart as separate pieces with only their 2mm
        margins between them, rather than as a strip to peel. Whether a boundary is
        scored or severed is the firmware's call and differs by model; either way
        the run has skipped the 24mm of dead tape per label, which is the point.

        Unchained: each label is its own feed-and-cut, exactly as a single label
        has always been printed. Separate labels, but only the first starts at a
        clean edge -- the rest carry the blank leader the cut left behind.

        Not `print_multi`: it leaves auto-cut off on the final page, which scores
        the last boundary but never frees the strip from the cassette.
        """
        printer, conn = self._connect()
        chained = self.chains and len(pages) > 1
        try:
            if self.cfg.precut:
                # Eject the ~24mm of tape sitting between the print head and the
                # cutter, so the label starts at a clean edge instead of carrying a
                # long blank leader. This is what Brother's own driver does; the
                # cost is one small scrap.
                printer.precut(pages[0].tape_cls())
            last = len(pages) - 1
            for i, page in enumerate(pages):
                end = not chained or i == last
                printer.print(
                    page.label,
                    margin_mm=self.cfg.margin_mm * self.x_scale,
                    half_cut=self.half_cut,
                    feed=end,
                    auto_cut=end,
                )
        except PTOUCH_ERRORS as exc:
            raise PrinterError(f"printing failed: {exc}") from exc
        finally:
            conn.close()
        return [], self.leaders(len(pages))


def make_backend(cfg: Config) -> Backend:
    return DryBackend(cfg) if cfg.backend == "dry" else HardwareBackend(cfg)
