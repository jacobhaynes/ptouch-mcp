import os

os.environ.setdefault("PTOUCH_BACKEND", "dry")

import pytest
from fastapi.testclient import TestClient

from ptouch_mcp import service
from ptouch_mcp.printer import LabelJob


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(service.backend, "out_dir", tmp_path)
    return TestClient(service.app)


def test_healthz(client):
    assert client.get("/healthz").json() == {"ok": True}


def test_status_reports_the_model_and_its_tapes(client):
    body = client.get("/status").json()
    assert body["connected"] is True
    assert body["transport"] == "dry"
    assert body["model"] == "PT-P710BT"
    assert 24 in body["supported_tape_mm"]


def test_print_writes_one_file_per_copy(client, tmp_path):
    body = client.post("/print", json={"text": "Garage", "copies": 3}).json()
    assert body["copies"] == 3
    assert len(list(tmp_path.glob("*.png"))) == 3


def test_print_rejects_too_many_copies(client):
    resp = client.post("/print", json={"text": "x", "copies": 999})
    assert resp.status_code == 400
    assert "or fewer" in resp.json()["detail"]


def test_print_rejects_overlong_text(client):
    resp = client.post("/print", json={"text": "x" * 500})
    assert resp.status_code == 400


def test_print_rejects_empty_text(client):
    assert client.post("/print", json={"text": ""}).status_code == 422


def test_print_rejects_tape_the_printer_cannot_take(client):
    assert client.post("/print", json={"text": "x", "tape_mm": 36}).status_code == 400


def test_preview_returns_png_and_prints_nothing(client, tmp_path):
    resp = client.post("/preview", json={"text": "Christmas Decor", "tape_mm": 12})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert resp.headers["X-Label-Size-Px"].endswith("x70")
    assert list(tmp_path.glob("*.png")) == []


def test_get_preview_returns_png_and_supports_font(client, tmp_path):
    resp = client.get("/preview", params={"text": "Garage Bolts", "tape_mm": 12, "font": "default"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert list(tmp_path.glob("*.png")) == []


def test_fonts_and_swatch_endpoints(client):
    resp = client.get("/fonts")
    assert resp.status_code == 200
    assert isinstance(resp.json()["fonts"], list)
    assert len(resp.json()["fonts"]) >= 1

    swatch = client.get("/fonts/swatch", params={"text": "Sample", "tape_mm": 12})
    assert swatch.status_code == 200
    assert swatch.headers["content-type"] == "image/png"
    assert swatch.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_unknown_font_returns_400(client):
    resp = client.post("/preview", json={"text": "Hello", "font": "no-such-font"})
    assert resp.status_code == 400
    assert "not found" in resp.json()["detail"]


def test_font_path_traversal_is_rejected(client):
    resp = client.post("/preview", json={"text": "Hello", "font": "/etc/hosts"})
    assert resp.status_code == 400


def test_swatch_rejects_overlong_text(client):
    resp = client.get("/fonts/swatch", params={"text": "x" * 500})
    assert resp.status_code == 400


def test_fonts_resolve_alias_crud_and_preview_header(client, tmp_path, monkeypatch):
    import json
    from pathlib import Path
    from ptouch_mcp import labels

    base_font = labels.resolve_font(None)
    font_dir = tmp_path / "fonts"
    cache_dir = tmp_path / "cache"
    font_dir.mkdir()
    cache_dir.mkdir()
    regular_ttf = font_dir / "Regular.ttf"
    regular_ttf.write_bytes(Path(base_font).read_bytes())
    (font_dir / "fonts.json").write_text(json.dumps({"regular": "Regular.ttf"}))

    monkeypatch.setattr(service.backend, "cfg", service.Config(
        backend="dry",
        model="PT-P710BT",
        font_dir=str(font_dir),
        font_cache_dir=str(cache_dir),
        font=str(regular_ttf),
        dry_run_dir=str(tmp_path),
    ))

    # /fonts/resolve returns font filename on valid alias and 400 on bad / traversal.
    ok = client.get("/fonts/resolve", params={"font": "regular"})
    assert ok.status_code == 200
    assert ok.json()["file"] == "Regular.ttf"
    assert client.get("/fonts/resolve", params={"font": "/etc/hosts"}).status_code == 400
    assert client.get("/fonts/resolve", params={"font": "no-such-font"}).status_code == 400

    # /preview includes X-Label-Font header.
    prev = client.get("/preview", params={"text": "Hi", "font": "regular", "tape_mm": 12})
    assert prev.status_code == 200
    assert prev.headers["X-Label-Font"] == "Regular.ttf"

    # /print JSON includes resolved font filename.
    printed = client.post("/print", json={"text": "Hi", "font": "regular"})
    assert printed.status_code == 200
    assert printed.json()["font"] == "Regular.ttf"

    # CRUD for custom aliases.
    created = client.post("/fonts/alias", json={"alias": "pantry", "font": "regular"})
    assert created.status_code == 200
    assert created.json()["alias"] == "pantry"

    listed = client.get("/fonts").json()["fonts"]
    assert any(f["name"] == "pantry" and f["source"] == "custom" for f in listed)

    deleted = client.delete("/fonts/alias/pantry")
    assert deleted.status_code == 200
    assert deleted.json()["removed"] is True


def _closed_port() -> int:
    """A port nothing is listening on, so connecting refuses immediately."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_unreachable_network_printer_reports_status_instead_of_raising():
    """A dead printer must not turn /status into a 500.

    LabelPrinter.__init__ opens the connection, so the failure surfaces from
    constructing the printer rather than from a later connect() call.
    """
    from ptouch_mcp.config import Config
    from ptouch_mcp.printer import make_backend

    backend = make_backend(
        Config(
            backend="hardware",
            transport="network",
            model="PT-P750W",
            host="127.0.0.1",
            network_port=_closed_port(),
            connect_retries=1,
        )
    )
    st = backend.status()
    assert st.connected is False
    assert "cannot reach the printer on 127.0.0.1:" in st.detail


def test_network_transport_requires_an_address():
    from ptouch_mcp.config import Config
    from ptouch_mcp.printer import make_backend

    backend = make_backend(
        Config(
            backend="hardware", transport="network", model="PT-P750W",
            host="", connect_retries=1,
        )
    )
    assert backend.status().connected is False
    assert "PTOUCH_HOST_ADDR" in backend.status().detail


def _hardware(**kw):
    from ptouch_mcp.config import Config
    from ptouch_mcp.printer import make_backend

    kw.setdefault("host", "127.0.0.1")
    kw.setdefault("network_port", _closed_port())
    kw.setdefault("model", "PT-P750W")
    return make_backend(Config(backend="hardware", transport="network", **kw))


def test_a_busy_printer_is_retried_before_giving_up(monkeypatch):
    """A timeout means something holds the printer's single session: retry.

    Simulated rather than using a closed port, because a refused connection is
    now deliberately treated as a dead printer and not retried.
    """
    from ptouch import PrinterTimeoutError

    backend = _hardware(connect_retries=3)
    monkeypatch.setattr("ptouch_mcp.printer.time.sleep", lambda _: None)

    attempts = []

    def busy(_conn):
        attempts.append(1)
        raise PrinterTimeoutError("timed out after 5.0s")

    monkeypatch.setattr(backend, "print_model", busy)
    with pytest.raises(Exception) as exc:
        backend.print([LabelJob("x", 1)], tape_mm=12)
    assert len(attempts) == 3
    assert "accept one connection at a time" in str(exc.value)


def test_status_probes_once_instead_of_working_through_the_retries(monkeypatch):
    """Status is a probe: a caller is waiting on it, so it must not stall."""
    from ptouch import PrinterTimeoutError

    backend = _hardware(connect_retries=5)
    monkeypatch.setattr("ptouch_mcp.printer.time.sleep", lambda _: None)

    attempts = []

    def busy(_conn):
        attempts.append(1)
        raise PrinterTimeoutError("timed out after 5.0s")

    monkeypatch.setattr(backend, "print_model", busy)
    assert backend.status().connected is False
    assert len(attempts) == 1, "status must not work through the whole retry schedule"


def test_status_reports_busy_rather_than_unreachable_during_a_print():
    """A print holds the printer's only session.

    Competing for it made status report the printer unreachable every time a
    label printed, which anything polling would see as the device flapping.
    """
    backend = _hardware()
    backend._lock.acquire()
    try:
        st = backend.status()
    finally:
        backend._lock.release()
    assert st.connected is True
    assert st.busy is True
    assert st.detail == "printing"


def test_mcp_endpoint_answers_for_non_localhost_host_headers():
    """The SDK's default DNS-rebinding protection only allows 127.0.0.1.

    This service is meant to be called across a LAN, so a Host header naming
    anything other than localhost must not be rejected with 421.

    Hosts here are documentation-reserved on purpose: any non-localhost value
    exercises the same branch, so there is no reason to name a real one.

    All the cases share one TestClient, rather than parametrising: the client's
    context manager runs the app lifespan, and the MCP session manager refuses to
    start twice on the same app instance.
    """
    hosts = ["192.0.2.10:8090", "label-printer.example:8090", "printer.local"]
    with TestClient(service.app) as c:
        for host in hosts:
            resp = c.post(
                "/mcp/",
                headers={
                    "Host": host,
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "0"},
                    },
                },
            )
            assert resp.status_code != 421, f"Host {host!r} rejected; MCP unreachable over a LAN"
            assert resp.status_code < 400, f"Host {host!r} -> {resp.status_code}"


def _dry(**kw):
    from ptouch_mcp.config import Config
    from ptouch_mcp.printer import make_backend

    return make_backend(Config(backend="dry", model=kw.pop("model", "PT-P750W"), **kw))


def test_half_cut_follows_the_printer_when_unset():
    assert _dry().half_cut is True                      # P750W can half cut
    assert _dry(model="PT-P710BT").half_cut is False    # P710BT cannot


def test_half_cut_can_be_turned_off_explicitly():
    assert _dry(half_cut=False).half_cut is False


def test_half_cut_cannot_be_forced_on_a_printer_that_lacks_it():
    """The P710BT ignores the command, which would silently yield one uncut strip."""
    assert _dry(model="PT-P710BT", half_cut=True).half_cut is False


def test_an_unreachable_printer_is_not_retried_as_if_it_were_busy(monkeypatch):
    """Refused/no-route means the printer is off, not that something holds it.

    Retrying cannot help, and the full schedule turned a sleeping printer into a
    13-second wait with advice to hunt for a competing print job.
    """
    backend = _hardware(connect_retries=4)
    monkeypatch.setattr("ptouch_mcp.printer.time.sleep", lambda _: None)

    attempts = []
    real = backend._new_connection
    monkeypatch.setattr(backend, "_new_connection", lambda: (attempts.append(1), real())[1])

    st = backend.status()
    assert st.connected is False
    assert len(attempts) == 1, "a refused connection must not be retried"
    assert "powered off or asleep" in st.detail


# --- batches ---------------------------------------------------------------


def test_a_batch_prints_each_label_in_order(client, tmp_path):
    body = client.post(
        "/print", json={"labels": ["Winter Gear", "Camping", "Tools"]}
    ).json()
    assert body["copies"] == 3
    assert [lbl["text"] for lbl in body["labels"]] == ["Winter Gear", "Camping", "Tools"]
    assert len(sorted(tmp_path.glob("*.png"))) == 3


def test_a_batch_entry_can_ask_for_several_copies(client, tmp_path):
    body = client.post(
        "/print", json={"labels": [{"text": "Bin A", "copies": 2}, {"text": "Bin B"}]}
    ).json()
    assert body["copies"] == 3
    assert [(lbl["text"], lbl["copies"]) for lbl in body["labels"]] == [
        ("Bin A", 2),
        ("Bin B", 1),
    ]
    assert len(list(tmp_path.glob("*.png"))) == 3


def test_a_single_label_keeps_the_response_it_always_had(client):
    body = client.post("/print", json={"text": "Garage"}).json()
    assert body["text"] == "Garage"
    assert body["copies"] == 1
    assert "width_px" in body and "size_mm" in body
    assert "labels" not in body, "one label should not grow a batch list"


def test_a_batch_reports_the_tape_its_chaining_saved(tmp_path):
    """Three labels in one run cost one leader instead of three."""
    from ptouch_mcp.printer import LEADER_MM, LabelJob

    backend = _dry(dry_run_dir=str(tmp_path))      # P750W: has the half cutter
    batch = backend.print([LabelJob(t, 1) for t in "abc"], tape_mm=12).as_dict()
    assert batch["tape_saved_mm"] == pytest.approx(2 * LEADER_MM)

    alone = backend.print([LabelJob("a", 1)], tape_mm=12).as_dict()
    assert alone["tape_saved_mm"] == 0

    # Used = what the labels measure, plus the one leader the run still pays.
    assert batch["tape_used_mm"] > LEADER_MM


def test_a_printer_that_cannot_half_cut_saves_nothing_on_a_batch():
    """Without a half cutter each label needs its own feed-and-cut, leader included."""
    backend = _dry(model="PT-P710BT")
    assert backend.chains is False
    assert backend.leaders(5) == 5
    assert _dry(model="PT-P750W").leaders(5) == 1


def test_text_and_labels_are_mutually_exclusive(client):
    assert client.post("/print", json={"text": "a", "labels": ["b"]}).status_code == 422
    assert client.post("/print", json={}).status_code == 422
    assert client.post("/print", json={"labels": []}).status_code == 422
    assert client.post("/print", json={"labels": [""]}).status_code == 422


def test_a_run_is_capped(client):
    resp = client.post("/print", json={"labels": ["x"] * 4, "copies": 1})
    assert resp.status_code == 200
    resp = client.post("/print", json={"labels": [{"text": "x", "copies": 20}] * 3})
    assert resp.status_code == 400
    assert "at most" in resp.json()["detail"]


def test_a_label_that_cannot_be_built_stops_the_whole_run(client, tmp_path):
    """Rendering happens before any tape moves, so a bad entry wastes none of it."""
    resp = client.post(
        "/print", json={"labels": ["fine", "\n".join("abcdefgh")], "tape_mm": 3.5}
    )
    assert resp.status_code == 400
    assert list(tmp_path.glob("*.png")) == [], "nothing should have printed"


def _recording_printer(backend, monkeypatch):
    """Capture the cut arguments each page is sent with, printing nothing."""
    calls = []

    class FakePrinter:
        def __init__(self, _conn):
            pass

        def precut(self, _tape):
            calls.append(("precut",))

        def print(self, _label, **kw):
            calls.append(("print", kw["feed"], kw["auto_cut"], kw["half_cut"]))

    monkeypatch.setattr(backend, "print_model", FakePrinter)
    monkeypatch.setattr(backend, "_new_connection", lambda: (_Conn(), "fake"))
    return calls


class _Conn:
    def close(self):
        pass


def test_a_chained_run_half_cuts_between_and_full_cuts_once_at_the_end(monkeypatch):
    """The tape never travels back to the cutter mid-run, so no leader is remade.

    Every page but the last goes out with feed off, which is what keeps the run
    continuous; only the last one feeds out and full-cuts, freeing the strip.
    """
    backend = _hardware()
    calls = _recording_printer(backend, monkeypatch)

    backend.print([LabelJob("a", 1), LabelJob("b", 2)], tape_mm=12)

    assert calls == [
        ("precut",),                 # one scrap for the whole run
        ("print", False, False, True),
        ("print", False, False, True),
        ("print", True, True, True),  # feed out and cut the strip free
    ]


def test_a_single_label_is_sent_exactly_as_it_always_was(monkeypatch):
    """Jake's single-label output is tuned; batching must not have moved it."""
    backend = _hardware()
    calls = _recording_printer(backend, monkeypatch)

    backend.print([LabelJob("a", 1)], tape_mm=12)

    assert calls == [("precut",), ("print", True, True, True)]


def test_without_a_half_cutter_every_label_feeds_and_cuts(monkeypatch):
    """One long inseparable strip would be worse than paying the leader."""
    backend = _hardware(model="PT-P710BT")
    calls = _recording_printer(backend, monkeypatch)

    backend.print([LabelJob("a", 1), LabelJob("b", 1)], tape_mm=12)

    assert calls == [
        ("precut",),
        ("print", True, True, False),
        ("print", True, True, False),
    ]


def test_a_batch_opens_one_connection_for_the_whole_run(monkeypatch):
    backend = _hardware()
    opened = []
    calls = _recording_printer(backend, monkeypatch)
    real = backend._new_connection
    monkeypatch.setattr(
        backend, "_new_connection", lambda: (opened.append(1), real())[1]
    )

    backend.print([LabelJob("a", 4)], tape_mm=12)

    assert len(opened) == 1
    assert sum(1 for c in calls if c[0] == "print") == 4


# --- QR codes --------------------------------------------------------------


def test_print_single_qr_only_and_text_with_qr(client, tmp_path):
    qr = "https://example.com/q/1"
    resp = client.post("/print", json={"qr": qr, "tape_mm": 12})
    assert resp.status_code == 200
    body = resp.json()
    assert body["qr"] == qr
    assert body["text"] == ""
    assert body["copies"] == 1

    resp2 = client.post("/print", json={"text": "", "qr": qr, "tape_mm": 12})
    assert resp2.status_code == 200
    assert resp2.json()["qr"] == qr

    resp3 = client.post("/print", json={"text": "Bin A", "qr": qr, "tape_mm": 12})
    assert resp3.status_code == 200
    assert resp3.json()["text"] == "Bin A"
    assert resp3.json()["qr"] == qr
    assert len(list(tmp_path.glob("*.png"))) == 3


def test_print_qr_validation(client):
    assert client.post("/print", json={"text": ""}).status_code == 422
    assert client.post("/print", json={"qr": ""}).status_code == 422
    assert client.post("/print", json={"text": "Bin", "qr": ""}).status_code == 422
    assert client.post("/print", json={"qr": "https://example.com", "labels": ["a"]}).status_code == 422
    assert client.post("/print", json={"labels": [{"text": ""}]}).status_code == 422
    assert client.post("/print", json={"qr": "https://example.com/x", "tape_mm": 3.5}).status_code == 400


def test_print_batch_with_qr(client, tmp_path):
    resp = client.post(
        "/print",
        json={
            "tape_mm": 12,
            "labels": [
                "Plain",
                {"qr": "https://example.com/q/only"},
                {"text": "Bin B", "qr": "https://example.com/q/b", "copies": 2},
            ],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["copies"] == 4
    assert body["labels"][0]["text"] == "Plain"
    assert "qr" not in body["labels"][0]
    assert body["labels"][1]["qr"] == "https://example.com/q/only"
    assert body["labels"][1]["text"] == ""
    assert body["labels"][2]["text"] == "Bin B"
    assert body["labels"][2]["qr"] == "https://example.com/q/b"
    assert body["labels"][2]["copies"] == 2
    assert len(list(tmp_path.glob("*.png"))) == 4


def test_preview_post_and_get_with_qr(client, tmp_path):
    qr = "https://example.com/q/preview"
    r1 = client.post("/preview", json={"qr": qr, "tape_mm": 12})
    assert r1.status_code == 200
    assert r1.headers["content-type"] == "image/png"
    assert r1.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert r1.headers["X-Label-Size-Px"].endswith("x70")

    r2 = client.get("/preview", params={"text": "Bin A", "qr": qr, "tape_mm": 12})
    assert r2.status_code == 200
    assert r2.headers["content-type"] == "image/png"
    assert r2.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert list(tmp_path.glob("*.png")) == []


def test_mcp_tools_support_qr(client, tmp_path):
    res = service.print_label(text="Bin A", qr="https://example.com/q/m1", tape_mm=12)
    assert res["qr"] == "https://example.com/q/m1"
    assert res["copies"] == 1

    prev = service.preview_label(qr="https://example.com/q/m2", tape_mm=12)
    assert prev.data[:8] == b"\x89PNG\r\n\x1a\n"

    batch_legacy = service.print_labels(texts=["One", "Two"], tape_mm=12)
    assert batch_legacy["copies"] == 2

    batch_items = service.print_labels(
        items=[
            {"text": "A", "qr": "https://example.com/q/a"},
            {"qr": "https://example.com/q/b", "copies": 2},
        ],
        tape_mm=12,
    )
    assert batch_items["copies"] == 3
    assert batch_items["labels"][0]["qr"] == "https://example.com/q/a"
    assert batch_items["labels"][1]["qr"] == "https://example.com/q/b"
    assert len(list(tmp_path.glob("*.png"))) == 6

    err = service.print_labels(texts=["x"], items=[{"text": "y"}])
    assert "error" in err
    err2 = service.print_labels()
    assert "error" in err2
