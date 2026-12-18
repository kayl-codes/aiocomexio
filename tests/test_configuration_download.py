"""The configuration download of the system dashboard: what is sent, what is accepted as the file, how it fails."""

import asyncio
import gzip
import logging
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from multidict import CIMultiDict

from aiocomexio import (
    ComexioAuthenticationError,
    ComexioClient,
    ComexioConnectionError,
    ComexioDataError,
    ComexioResponseError,
)
from aiocomexio import client as client_module
from tests.fake_comexio import LOGIN_PAGE, SESSION_COOKIE, SESSION_VALUE, FakeComexio, Handler

PATH = "/admin/admin_dashboard/download"
DASHBOARD_PATH = "/admin/admin_dashboard/home/"
# Synthetic: a gzip file of made-up text, like the real configuration starts with the gzip magic.
CONFIG = gzip.compress(b"synthetic configuration " * 40)
WHAT = "Configuration download"


def _handler(
    body: bytes, *, status: int = 200, content_type: str = "application/cfg", headers: dict[str, str] | None = None
) -> Handler:
    async def handler(request: web.Request) -> web.Response:
        if request.cookies.get(SESSION_COOKIE) != SESSION_VALUE:
            return web.Response(text=LOGIN_PAGE, content_type="text/html")
        return web.Response(body=body, status=status, content_type=content_type, headers=headers)

    return handler


async def test_download_configuration_returns_the_file_unchanged(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG))

    assert await logged_in.download_configuration() == CONFIG
    assert len(comexio.received_at("POST", PATH)) == 1


async def test_download_configuration_sends_the_dashboards_own_form(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG))

    await logged_in.download_configuration(day=date(2026, 12, 18))

    (request,) = comexio.received_at("POST", PATH)
    assert request.form == {"date": "2026-12-18", "download_configuration": "Erstellen"}
    assert request.referer == f"{logged_in._base_url}{DASHBOARD_PATH}"


async def test_download_configuration_asks_for_the_date_of_today_by_default(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG))
    before = date.today()

    await logged_in.download_configuration()

    (request,) = comexio.received_at("POST", PATH)
    assert request.form["date"] in {before.isoformat(), date.today().isoformat()}  # not flaky around midnight


async def test_download_configuration_reads_a_body_that_arrives_in_pieces(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/cfg"})
        await response.prepare(request)
        for index in range(0, len(CONFIG), 7):
            await response.write(CONFIG[index : index + 7])
            await asyncio.sleep(0)
        return response

    comexio.serve("POST", PATH, handler)

    assert await logged_in.download_configuration() == CONFIG


async def test_download_configuration_asks_for_an_unencoded_answer(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    asked_for: list[str | None] = []

    async def handler(request: web.Request) -> web.Response:
        asked_for.append(request.headers.get("Accept-Encoding"))
        return web.Response(body=CONFIG, content_type="application/cfg")

    comexio.serve("POST", PATH, handler)

    assert await logged_in.download_configuration() == CONFIG
    assert asked_for == ["identity"]


async def test_download_configuration_accepts_the_identity_content_encoding(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG, headers={"Content-Encoding": "identity"}))

    assert await logged_in.download_configuration() == CONFIG


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br"])
async def test_download_configuration_refuses_an_answer_with_a_transfer_coding(
    logged_in: ComexioClient, comexio: FakeComexio, encoding: str
) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG, headers={"Content-Encoding": encoding}))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: the answer came {encoding!r}-encoded, not unencoded"


async def test_download_configuration_needs_the_admin_session(client: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG))

    with pytest.raises(ComexioAuthenticationError) as info:
        await client.download_configuration()

    assert str(info.value) == f"Comexio served the login form, the session is not logged in ({WHAT})"


async def test_download_configuration_of_an_expired_session_raises_authentication_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(LOGIN_PAGE.encode(), content_type="text/html"))

    with pytest.raises(ComexioAuthenticationError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"Comexio served the login form, the session is not logged in ({WHAT})"


@pytest.mark.parametrize(
    "body",
    [b"", b"<html>no file</html>", b"\x00" * 64, b"x" + CONFIG],
    ids=["empty", "html", "zeros", "gzip-not-at-the-start"],
)
async def test_download_configuration_that_is_no_gzip_file_raises_without_quoting_it(
    logged_in: ComexioClient, comexio: FakeComexio, body: bytes
) -> None:
    comexio.serve("POST", PATH, _handler(body, content_type="text/html"))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: the answer ('text/html', {len(body)} bytes) is no gzip file"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (CONFIG[:-8], "the gzip file is incomplete"),
        (CONFIG[:20], "the gzip file is incomplete"),
        (b"\x1f\x8b", "the gzip file is incomplete"),
        (CONFIG + b"\x00", "the gzip file is followed by other data"),
        (CONFIG + CONFIG, "the gzip file is followed by other data"),
        (CONFIG[:-8] + b"\x00" * 8, "the gzip file is damaged"),
        (b"\x1f\x8b" + b"\xff" * 40, "the gzip file is damaged"),
    ],
    ids=["no-trailer", "cut-short", "bare-magic", "one-byte-after", "two-files", "wrong-checksum", "garbage-header"],
)
async def test_download_configuration_that_is_no_complete_gzip_file_raises_without_quoting_it(
    logged_in: ComexioClient, comexio: FakeComexio, body: bytes, message: str
) -> None:
    comexio.serve("POST", PATH, _handler(body))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: {message}"


async def test_download_configuration_finds_bytes_after_the_end_behind_a_later_step(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_CONFIGURATION_UNPACK_STEP", 16)
    comexio.serve("POST", PATH, _handler(CONFIG + b"tail" * 20))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: the gzip file is followed by other data"


@pytest.mark.parametrize("step_delta", [0, -1], ids=["end-on-the-step-border", "end-inside-the-step"])
async def test_download_configuration_finds_one_byte_after_the_end_at_the_step_border(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch, step_delta: int
) -> None:
    monkeypatch.setattr(client_module, "_CONFIGURATION_UNPACK_STEP", len(CONFIG) + step_delta)
    comexio.serve("POST", PATH, _handler(CONFIG + b"x"))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: the gzip file is followed by other data"


@pytest.mark.parametrize(("limit_delta", "fails"), [(0, False), (-1, True)], ids=["at-the-limit", "one-over"])
async def test_download_configuration_counts_the_unpacked_size_over_all_steps(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch, limit_delta: int, fails: bool
) -> None:
    unpacked_size = len(gzip.decompress(CONFIG))
    monkeypatch.setattr(client_module, "_CONFIGURATION_UNPACK_STEP", 7)
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_UNPACKED_BYTES", unpacked_size + limit_delta)
    comexio.serve("POST", PATH, _handler(CONFIG))

    if fails:
        with pytest.raises(ComexioDataError):
            await logged_in.download_configuration()
    else:
        assert await logged_in.download_configuration() == CONFIG


@pytest.mark.parametrize("step", [1, 5, 64, 960, 961])
def test_a_valid_file_is_complete_for_every_step_size(monkeypatch: pytest.MonkeyPatch, step: int) -> None:
    # The unpacked size (960 bytes) is a multiple of some steps: output held back by a step's limit must still count.
    monkeypatch.setattr(client_module, "_CONFIGURATION_UNPACK_STEP", step)

    client_module._require_complete_gzip(bytearray(CONFIG), WHAT)


async def test_download_configuration_returns_a_file_that_takes_many_unpacking_steps(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_CONFIGURATION_UNPACK_STEP", 7)
    comexio.serve("POST", PATH, _handler(CONFIG))

    assert await logged_in.download_configuration() == CONFIG


async def test_download_configuration_refuses_a_file_that_unpacks_too_large(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_UNPACKED_BYTES", 100)
    comexio.serve("POST", PATH, _handler(CONFIG))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: the unpacked configuration is larger than the allowed size"


async def test_download_configuration_that_holds_login_form_text_inside_the_file_stays_a_file(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    # The login form is only looked for in an answer that is no gzip file; a real file may hold any text.
    body = gzip.compress(LOGIN_PAGE.encode())
    comexio.serve("POST", PATH, _handler(body))

    assert await logged_in.download_configuration() == body


class _Pieces:
    """A response body that hands over the given pieces one read at a time, then ends."""

    def __init__(self, *pieces: bytes) -> None:
        self.pieces = list(pieces)
        self.requested: list[int] = []

    async def read(self, size: int) -> bytes:
        self.requested.append(size)
        return self.pieces.pop(0) if self.pieces else b""


def _stub_response(content: object, *, length: int | None = None, content_type: str = "application/cfg") -> Any:
    return SimpleNamespace(
        headers=CIMultiDict[str](), content=content, content_type=content_type, content_length=length
    )


async def test_read_configuration_refuses_an_answer_shorter_than_its_content_length() -> None:
    resp = _stub_response(_Pieces(CONFIG[:10]), length=len(CONFIG))

    with pytest.raises(ComexioDataError) as info:
        await client_module._read_configuration(resp, WHAT)

    assert str(info.value) == f"{WHAT}: 10 of {len(CONFIG)} announced bytes arrived"


async def test_read_configuration_reports_a_cut_gzip_file_by_its_content_length() -> None:
    resp = _stub_response(_Pieces(CONFIG[:20]), length=len(CONFIG))

    with pytest.raises(ComexioDataError) as info:
        await client_module._read_configuration(resp, WHAT)

    assert str(info.value) == f"{WHAT}: 20 of {len(CONFIG)} announced bytes arrived"


async def test_read_configuration_of_an_empty_body_without_content_length_is_no_gzip_file() -> None:
    resp = _stub_response(_Pieces())

    with pytest.raises(ComexioDataError) as info:
        await client_module._read_configuration(resp, WHAT)

    assert str(info.value) == f"{WHAT}: the answer ('application/cfg', 0 bytes) is no gzip file"


async def test_read_configuration_of_exactly_the_cap_without_content_length_is_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_BYTES", len(CONFIG))
    content = _Pieces(CONFIG[:5], CONFIG[5:])

    assert await client_module._read_configuration(_stub_response(content), WHAT) == CONFIG
    assert max(content.requested) <= len(CONFIG) + 1


async def test_read_configuration_refuses_an_announced_size_over_the_cap_before_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_BYTES", 10)
    content = _Pieces(b"x")
    resp = _stub_response(content, length=11)

    with pytest.raises(ComexioDataError) as info:
        await client_module._read_configuration(resp, WHAT)

    assert str(info.value) == f"{WHAT}: the configuration is larger than 10 bytes"
    assert content.requested == []


async def test_read_configuration_never_asks_for_more_than_one_byte_over_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_BYTES", 10)

    class Endless(_Pieces):
        async def read(self, size: int) -> bytes:
            self.requested.append(size)
            return b"x" * min(size, 4)  # a body that never ends, handed over in pieces of four bytes

    content = Endless()
    resp = _stub_response(content)

    with pytest.raises(ComexioDataError):
        await client_module._read_configuration(resp, WHAT)

    # Every read asks only for what is left up to one byte over the cap: 11, then 11 - 4, then 11 - 8.
    assert content.requested == [11, 7, 3]


async def test_read_configuration_does_not_keep_the_body_after_it_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[bytearray] = []
    original = client_module._configuration_from

    def spy(body: bytearray, resp: aiohttp.ClientResponse, what: str) -> bytes:
        captured.append(body)
        return original(body, resp, what)

    monkeypatch.setattr(client_module, "_configuration_from", spy)
    resp = _stub_response(_Pieces(b"<html>secret-password-page"), content_type="text/html")

    with pytest.raises(ComexioDataError):
        await client_module._read_configuration(resp, WHAT)

    assert len(captured[0]) == 0


@pytest.mark.parametrize("status", [200, 401, 403, 404, 500, 503])
async def test_download_configuration_errors_and_logs_do_not_hold_the_body(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    comexio.serve("POST", PATH, _handler(b"<html>secret-password-page", status=status, content_type="text/html"))

    with pytest.raises((ComexioDataError, ComexioResponseError)) as info:
        await logged_in.download_configuration()

    assert "secret" not in str(info.value)
    assert "secret" not in caplog.text
    assert (info.value.status if isinstance(info.value, ComexioResponseError) else 200) == status


async def test_download_configuration_asks_for_a_datetime_as_its_date_only(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(CONFIG))

    await logged_in.download_configuration(day=datetime(2026, 1, 5, 23, 30, tzinfo=timezone(timedelta(hours=14))))

    (request,) = comexio.received_at("POST", PATH)
    assert request.form == {"date": "2026-01-05", "download_configuration": "Erstellen"}


async def test_download_configuration_of_an_error_status_names_the_status_and_no_page(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(b"secret-password-page", status=500, content_type="text/html"))

    with pytest.raises(ComexioResponseError) as info:
        await logged_in.download_configuration()

    assert info.value.status == 500
    assert info.value.body is None
    assert str(info.value) == f"{WHAT} failed: HTTP 500"


async def test_download_configuration_refuses_a_file_larger_than_the_cap(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = len(CONFIG) - 1
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_BYTES", cap)
    comexio.serve("POST", PATH, _handler(CONFIG))

    with pytest.raises(ComexioDataError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: the configuration is larger than {cap} bytes"


async def test_download_configuration_of_exactly_the_cap_is_returned(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_MAX_CONFIGURATION_BYTES", len(CONFIG))
    comexio.serve("POST", PATH, _handler(CONFIG))

    assert await logged_in.download_configuration() == CONFIG


async def test_download_configuration_that_stalls_times_out(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_CONFIGURATION_TIMEOUT_SEC", 0.05)

    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/cfg"})
        await response.prepare(request)
        await response.write(CONFIG[:3])
        await asyncio.sleep(30)
        return response

    comexio.serve("POST", PATH, handler)

    with pytest.raises(ComexioConnectionError) as info:
        await logged_in.download_configuration()

    assert str(info.value) == f"{WHAT}: not read within 0.05 s"
    assert len(comexio.received_at("POST", PATH)) == 1


async def test_download_configuration_cut_off_by_the_server_raises_a_connection_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    async def handler(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse(headers={"Content-Type": "application/cfg", "Content-Length": str(len(CONFIG))})
        await response.prepare(request)
        await response.write(CONFIG[:3])
        assert request.transport is not None
        request.transport.close()
        return response

    comexio.serve("POST", PATH, handler)

    with pytest.raises(ComexioConnectionError) as info:
        await logged_in.download_configuration()

    cause = info.value.__cause__
    assert isinstance(cause, aiohttp.ClientError)
    assert str(info.value) == f"{WHAT} failed: {client_module._transport_error_text(cause)}"
    assert len(comexio.received_at("POST", PATH)) == 1


async def test_download_configuration_is_sent_once_and_not_repeated_after_a_failure(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("POST", PATH, _handler(b"", status=502, content_type="text/html"))

    with pytest.raises(ComexioResponseError):
        await logged_in.download_configuration()

    assert len(comexio.received_at("POST", PATH)) == 1
