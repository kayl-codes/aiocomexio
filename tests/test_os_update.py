"""The OS update check: the offered version, the version comparison and the release notes of the download page."""

import asyncio
import gzip
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aiocomexio import (
    ComexioConnectionError,
    ComexioDataError,
    ComexioRequestRejectedError,
    OsUpdate,
    OsUpdateStatus,
    is_newer_version,
    parse_release_notes,
)
from aiocomexio import os_update as os_update_module
from aiocomexio.os_update import (
    MAX_OS_UPDATE_INFO_CHARS,
    MAX_RELEASE_NOTE_CHARS,
    MAX_RELEASE_NOTE_ITEMS,
    fetch_release_notes,
    parse_os_update,
    parse_os_update_started,
    parse_os_update_status,
    version_tuple,
)
from tests.common import load_fixture

_ANSWER = {
    "ok": True,
    "firmware": "version=11.1.6",
    "firmware_date": "time=2026.12.15-12:09:17",
    "beta_firmware": "version=11.1 beta=1",
    "beta_firmware_date": "time=2026.05.12-04:55:47",
}


def test_parse_os_update_reads_the_release_channel_only() -> None:
    assert parse_os_update(_ANSWER) == OsUpdate(release_version="11.1.6")


def test_parse_os_update_takes_the_version_before_further_fields() -> None:
    assert parse_os_update({"ok": True, "firmware": "version=11.1.6 beta=1"}) == OsUpdate(release_version="11.1.6")


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"ok": False, "firmware": "version=11.1.6"},
        {"ok": "ok", "firmware": "version=11.1.6"},
        {"ok": True},
        {"ok": True, "firmware": 11.1},
        {"ok": True, "firmware": "version=beta"},
        {"ok": True, "firmware": "version=11"},
        {"ok": True, "firmware": "version=11.1.6.7.8"},
        {"ok": True, "beta_firmware": "version=11.2 beta=1"},
        {"ok": 1, "firmware": "version=11.1.6"},
        {"ok": True, "firmware": "beta_version=11.1.6"},
        {"ok": True, "firmware": "version=11.1.6."},
        {"ok": True, "firmware": "version=1." + "9" * 5000},
    ],
)
def test_parse_os_update_rejects_an_answer_without_a_release_version(payload: Any) -> None:
    with pytest.raises(ComexioDataError):
        parse_os_update(payload)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("11.1.6", (11, 1, 6)),
        ("11.2", (11, 2)),
        ("1.2.3.4", (1, 2, 3, 4)),
        ("11.1.6\n", None),
        ("11.\u0661", None),  # non-ASCII digits
        ("1." + "9" * 5000, None),  # int() would refuse it
        ("11", None),
        ("11.1.x", None),
        ("", None),
        ("v11.1.6", None),
    ],
)
def test_version_tuple(version: str, expected: tuple[int, ...] | None) -> None:
    assert version_tuple(version) == expected


@pytest.mark.parametrize(
    ("offered", "installed", "expected"),
    [
        ("11.1.6", "11.1.5", True),
        ("11.1.6", "11.1.6", False),
        ("11.1.5", "11.1.6", False),  # an older version is ignored
        ("11.1.10", "11.1.9", True),  # numbers, not text
        ("11.2", "11.1.9", True),
        ("11.2", "11.2.0", False),  # a shorter version counts as padded with zeros
        ("11.2.0", "11.2", False),
        ("12.0", "11.9.9", True),
        ("11.1.6", "unbekannt", False),
        ("beta", "11.1.5", False),
        ("11.1.6", "", False),
        ("11.2.1", "11.2", True),  # padded with zeros, a non-zero tail still counts
        ("1." + "9" * 5000, "1.0", False),
    ],
)
def test_is_newer_version(offered: str, installed: str, expected: bool) -> None:
    assert is_newer_version(offered, installed) is expected


def test_parse_release_notes_returns_the_entries_of_the_version_as_plain_text() -> None:
    notes = parse_release_notes(load_fixture("release_notes_page.html"), "11.1.6")

    assert notes == (
        "#2001: Einstellungen & Werte fehlerhaft",
        "#2002: Eintrag mit Markup und Zeilenumbruch",
        "#2003: Zertifikat <script>alert(1)</script> Upload",
    )


def test_parse_release_notes_takes_the_block_of_exactly_that_version() -> None:
    page = load_fixture("release_notes_page.html")

    assert parse_release_notes(page, "11.1.0") == ("#1000: Erster synthetischer Eintrag",)
    # 11.1.6 is the prefix of 11.1.60: each version finds its own block only.
    assert parse_release_notes(page, "11.1.60") == ("#3000: Nur ein Versionspraefix",)


@pytest.mark.parametrize("version", ["11.1.7", "11.1.99", "11.1", "11", "", "11.1.x", ".*", "11.1.6|11.1.0"])
def test_parse_release_notes_without_a_block_is_empty(version: str) -> None:
    assert parse_release_notes(load_fixture("release_notes_page.html"), version) == ()


def test_parse_release_notes_of_a_page_without_headings_is_empty() -> None:
    assert parse_release_notes("<html><body>nichts</body></html>", "11.1.6") == ()
    assert parse_release_notes("", "11.1.6") == ()


def test_parse_release_notes_limits_count_and_length() -> None:
    items = "".join(f"<li>Eintrag {number}</li>" for number in range(MAX_RELEASE_NOTE_ITEMS + 5))
    long_entry = "x" * (MAX_RELEASE_NOTE_CHARS * 2)
    page = f"<h4>11.1.6:</h4><ul><li>{long_entry}</li>{items}</ul>"

    notes = parse_release_notes(page, "11.1.6")

    assert len(notes) == MAX_RELEASE_NOTE_ITEMS
    assert len(notes[0]) == MAX_RELEASE_NOTE_CHARS
    assert notes[0].endswith("...")
    assert notes[1] == "Eintrag 0"


def test_parse_release_notes_tolerates_markup_in_the_heading() -> None:
    page = '<h4 class="v"><strong>11.1.6</strong> :</h4>\n<ul class="x"><LI>Gross</LI></ul>'

    assert parse_release_notes(page, "11.1.6") == ("Gross",)


def test_parse_release_notes_heading_variants() -> None:
    assert parse_release_notes("<H4>11.1.6</H4><UL><LI>a</LI></UL>", "11.1.6") == ("a",)
    assert parse_release_notes("<h4>11.1.6:</h4>\n  <ul><li>a</li></ul>", "11.1.6") == ("a",)
    assert parse_release_notes("<h4>11.1.6&nbsp;:</h4><ul><li>a</li></ul>", "11.1.6") == ("a",)


@pytest.mark.parametrize(
    "page",
    [
        "<h3>11.1.6:</h3><ul><li>a</li></ul>",  # another heading level
        "<h4>11.1.6:</h4><p>text</p><ul><li>a</li></ul>",  # something between heading and list
        "<h4>11.1.6:</h4> text <ul><li>a</li></ul>",
        "<h4>11x1x6:</h4><ul><li>a</li></ul>",  # the dots are no wildcards
        "<h4>11.1.6:</h4><ol><li>a</li></ol>",
    ],
)
def test_parse_release_notes_requires_the_exact_shape(page: str) -> None:
    assert parse_release_notes(page, "11.1.6") == ()


def test_parse_release_notes_of_a_list_never_closed_gives_every_entry_read() -> None:
    assert parse_release_notes("<h4>11.1.6:</h4><ul><li>a</li><li>b", "11.1.6") == ("a", "b")


def test_parse_release_notes_drops_the_text_of_script_and_style_elements() -> None:
    page = "<h4>11.1.6:</h4><ul><li>a<script>evil()</script>b<style>p{}</style></li></ul>"

    assert parse_release_notes(page, "11.1.6") == ("ab",)


def test_parse_release_notes_a_huge_character_reference_is_a_data_error() -> None:
    page = "<h4>11.1.6:</h4><ul><li>&#" + "1" * 5000 + ";</li></ul>"

    with pytest.raises(ComexioDataError):
        parse_release_notes(page, "11.1.6")


def test_parse_release_notes_first_heading_of_a_version_wins() -> None:
    page = "<h4>11.1.6:</h4><ul><li>first</li></ul><h4>11.1.6:</h4><ul><li>second</li></ul>"

    assert parse_release_notes(page, "11.1.6") == ("first",)


def test_parse_release_notes_nested_list_ends_the_block_at_the_first_closing_tag() -> None:
    page = "<h4>11.1.6:</h4><ul><li>a<ul><li>inner</li></ul></li><li>b</li></ul>"

    assert parse_release_notes(page, "11.1.6") == ("a", "inner")


def test_parse_release_notes_counts_only_non_empty_entries_against_the_limit() -> None:
    items = "<li> </li>" * 3 + "".join(f"<li>e{number}</li>" for number in range(MAX_RELEASE_NOTE_ITEMS + 2))

    notes = parse_release_notes(f"<h4>11.1.6:</h4><ul>{items}</ul>", "11.1.6")

    assert len(notes) == MAX_RELEASE_NOTE_ITEMS
    assert notes[0] == "e0"


def test_parse_release_notes_cut_does_not_leave_a_space_before_the_ellipsis() -> None:
    text = "x" * (MAX_RELEASE_NOTE_CHARS - 4) + " " + "y" * 50

    notes = parse_release_notes(f"<h4>11.1.6:</h4><ul><li>{text}</li></ul>", "11.1.6")

    assert notes == ("x" * (MAX_RELEASE_NOTE_CHARS - 4) + "...",)


@pytest.mark.parametrize(
    "page",
    ["<h4>" * 60_000, "<h4 " * 60_000, "<h4>11.1.6:</h4><ul>" + "<li " * 60_000, "<h4>11.1.6:</h4>" + "<ul>" * 60_000],
    ids=["h4-starts", "h4-unterminated", "li-unterminated", "ul-repeated"],
)
def test_parse_release_notes_hostile_page_takes_linear_time(page: str) -> None:
    started = time.monotonic()
    parse_release_notes(page, "11.1.6")
    assert time.monotonic() - started < 2.0


@pytest.fixture
async def notes_server() -> AsyncIterator[
    Callable[[Callable[[web.Request], Awaitable[web.StreamResponse]]], Awaitable[str]]
]:
    """Starts a server for one handler and returns its URL; every server started is stopped afterwards."""
    servers: list[TestServer] = []

    async def start(handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> str:
        app = web.Application()
        app.router.add_get("/", handler)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        servers.append(server)
        return str(server.make_url("/"))

    yield start
    for server in servers:
        await server.close()


async def _fetch(monkeypatch: pytest.MonkeyPatch, url: str, version: str = "11.1.6") -> tuple[str, ...]:
    monkeypatch.setattr(os_update_module, "RELEASE_NOTES_URL", url)
    async with aiohttp.ClientSession() as session:
        return await fetch_release_notes(session, version)


async def test_fetch_release_notes(monkeypatch: pytest.MonkeyPatch, notes_server: Any) -> None:
    seen: dict[str, str] = {}

    async def handler(request: web.Request) -> web.Response:
        seen["accept_encoding"] = request.headers.get("Accept-Encoding", "")
        return web.Response(text=load_fixture("release_notes_page.html"), content_type="text/html")

    notes = await _fetch(monkeypatch, await notes_server(handler))

    assert notes[0] == "#2001: Einstellungen & Werte fehlerhaft"
    assert len(notes) == 3
    assert seen["accept_encoding"] == "gzip, identity"


async def test_fetch_release_notes_inflates_a_gzip_answer(monkeypatch: pytest.MonkeyPatch, notes_server: Any) -> None:
    async def handler(_: web.Request) -> web.Response:
        body = gzip.compress(load_fixture("release_notes_page.html").encode("utf-8"))
        return web.Response(body=body, headers={"Content-Encoding": "gzip"}, content_type="text/html")

    assert len(await _fetch(monkeypatch, await notes_server(handler))) == 3


@pytest.mark.parametrize("encoding", ["gzip", "x-gzip", " GZip "])
async def test_fetch_release_notes_names_of_the_gzip_coding(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any, encoding: str
) -> None:
    async def handler(_: web.Request) -> web.Response:
        body = gzip.compress(load_fixture("release_notes_page.html").encode("utf-8"))
        return web.Response(body=body, headers={"Content-Encoding": encoding}, content_type="text/html")

    assert len(await _fetch(monkeypatch, await notes_server(handler))) == 3


async def test_fetch_release_notes_takes_an_explicit_identity_coding(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        body = load_fixture("release_notes_page.html").encode("utf-8")
        return web.Response(body=body, headers={"Content-Encoding": "identity"}, content_type="text/html")

    assert len(await _fetch(monkeypatch, await notes_server(handler))) == 3


@pytest.mark.parametrize(("size", "refused"), [(1000, False), (1001, True)])
async def test_fetch_release_notes_cap_boundary_of_the_inflated_page(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any, size: int, refused: bool
) -> None:
    monkeypatch.setattr(os_update_module, "MAX_RELEASE_NOTES_PAGE_BYTES", 1000)
    page = b"<h4>11.1.6:</h4>".ljust(size, b" ")

    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=gzip.compress(page), headers={"Content-Encoding": "gzip"})

    url = await notes_server(handler)
    if refused:
        with pytest.raises(ComexioDataError) as err:
            await _fetch(monkeypatch, url)
        assert str(err.value) == "Release notes page is longer than 1000 bytes"
    else:
        assert await _fetch(monkeypatch, url) == ()


@pytest.mark.parametrize(("size", "refused"), [(1000, False), (1001, True)])
async def test_fetch_release_notes_cap_boundary_of_the_wire_size(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any, size: int, refused: bool
) -> None:
    monkeypatch.setattr(os_update_module, "MAX_RELEASE_NOTES_PAGE_BYTES", 1000)

    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=b"<h4>11.1.6:</h4>".ljust(size, b" "))

    url = await notes_server(handler)
    if refused:
        with pytest.raises(ComexioDataError):
            await _fetch(monkeypatch, url)
    else:
        assert await _fetch(monkeypatch, url) == ()


async def test_fetch_release_notes_refuses_truncated_gzip_data(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        body = gzip.compress(load_fixture("release_notes_page.html").encode("utf-8"))[:-20]
        return web.Response(body=body, headers={"Content-Encoding": "gzip"})

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page is truncated gzip data"


async def test_fetch_release_notes_refuses_an_empty_gzip_body(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=b"", headers={"Content-Encoding": "gzip"})

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page is truncated gzip data"


async def test_fetch_release_notes_page_without_any_heading_is_an_error(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(text="<html><body>Please accept cookies</body></html>", content_type="text/html")

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value).endswith("lists no version heading")


async def test_fetch_release_notes_page_with_other_versions_only_has_no_notes(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(text="<h4>11.1.0:</h4><ul><li>a</li></ul>", content_type="text/html")

    assert await _fetch(monkeypatch, await notes_server(handler)) == ()


async def test_fetch_release_notes_follows_a_few_redirects_but_not_a_chain(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    redirects_left = 0

    async def handler(_: web.Request) -> web.StreamResponse:
        nonlocal redirects_left
        if redirects_left > 0:
            redirects_left -= 1
            raise web.HTTPFound("/")
        return web.Response(text="<h4>11.1.6:</h4><ul><li>a</li></ul>", content_type="text/html")

    url = await notes_server(handler)
    redirects_left = os_update_module.MAX_RELEASE_NOTES_REDIRECTS - 1
    assert await _fetch(monkeypatch, url) == ("a",)
    redirects_left = os_update_module.MAX_RELEASE_NOTES_REDIRECTS
    with pytest.raises(ComexioConnectionError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page not reachable: TooManyRedirects"
    assert isinstance(err.value.__cause__, aiohttp.TooManyRedirects)


async def test_fetch_release_notes_refuses_a_gzip_bomb(monkeypatch: pytest.MonkeyPatch, notes_server: Any) -> None:
    monkeypatch.setattr(os_update_module, "MAX_RELEASE_NOTES_PAGE_BYTES", 1000)

    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=gzip.compress(b"a" * 100_000), headers={"Content-Encoding": "gzip"})

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page is longer than 1000 bytes"


async def test_fetch_release_notes_refuses_a_page_over_the_cap(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    monkeypatch.setattr(os_update_module, "MAX_RELEASE_NOTES_PAGE_BYTES", 1000)

    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=b"a" * 5000)

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page is longer than 1000 bytes"


async def test_fetch_release_notes_refuses_an_unknown_content_coding(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=b"\x00\x01", headers={"Content-Encoding": "br"})

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert "'br'" in str(err.value)


async def test_fetch_release_notes_refuses_broken_gzip_data(monkeypatch: pytest.MonkeyPatch, notes_server: Any) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(body=b"not gzip at all", headers={"Content-Encoding": "gzip"})

    url = await notes_server(handler)
    with pytest.raises(ComexioDataError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page is not valid gzip data"


async def test_fetch_release_notes_error_status_is_a_connection_error(
    monkeypatch: pytest.MonkeyPatch, notes_server: Any
) -> None:
    async def handler(_: web.Request) -> web.Response:
        return web.Response(status=503, text="down")

    url = await notes_server(handler)
    with pytest.raises(ComexioConnectionError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page answered with status 503"


async def test_fetch_release_notes_unreachable_is_a_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ComexioConnectionError) as err:
        await _fetch(monkeypatch, "http://127.0.0.1:1/")
    assert str(err.value).startswith("Release notes page not reachable: ")


async def test_fetch_release_notes_times_out(monkeypatch: pytest.MonkeyPatch, notes_server: Any) -> None:
    monkeypatch.setattr(os_update_module, "RELEASE_NOTES_TIMEOUT_SEC", 0.2)

    async def handler(_: web.Request) -> web.Response:
        await asyncio.sleep(5)
        return web.Response(text="late")

    url = await notes_server(handler)
    with pytest.raises(ComexioConnectionError) as err:
        await _fetch(monkeypatch, url)
    assert str(err.value) == "Release notes page not reachable: TimeoutError"


def test_parse_os_update_started_accepts_ok() -> None:
    parse_os_update_started({"ok": True})  # must not raise


def test_parse_os_update_started_refuses_ok_false() -> None:
    with pytest.raises(ComexioRequestRejectedError):
        parse_os_update_started({"ok": False})


@pytest.mark.parametrize("payload", [{}, {"ok": 0}, {"ok": 1}, {"ok": "true"}, {"ok": "false"}, {"ok": None}, [], None])
def test_parse_os_update_started_without_a_clear_answer_raises_a_data_error(payload: Any) -> None:
    with pytest.raises(ComexioDataError):
        parse_os_update_started(payload)


def test_parse_os_update_status_reads_the_flag_and_the_text() -> None:
    assert parse_os_update_status({"running": True, "info": "Download\n  Install\n"}) == OsUpdateStatus(
        running=True, info="Download Install"
    )
    assert parse_os_update_status({"running": False, "info": ""}) == OsUpdateStatus(running=False, info="")


@pytest.mark.parametrize("info", [None, 5, ["x"]])
def test_parse_os_update_status_without_a_text_has_an_empty_one(info: Any) -> None:
    assert parse_os_update_status({"running": True, "info": info}) == OsUpdateStatus(running=True, info="")
    assert parse_os_update_status({"running": True}) == OsUpdateStatus(running=True, info="")


def test_parse_os_update_status_shortens_a_long_text() -> None:
    status = parse_os_update_status({"running": True, "info": "x" * (MAX_OS_UPDATE_INFO_CHARS + 50)})

    assert len(status.info) == MAX_OS_UPDATE_INFO_CHARS
    assert status.info.endswith("...")


@pytest.mark.parametrize(
    ("info", "expected"),
    [
        ("x" * MAX_OS_UPDATE_INFO_CHARS, "x" * MAX_OS_UPDATE_INFO_CHARS),  # exactly at the limit: not shortened
        ("a" + " " * MAX_OS_UPDATE_INFO_CHARS + "b", "a b"),  # whitespace is folded before the text is measured
    ],
)
def test_parse_os_update_status_measures_the_folded_text(info: str, expected: str) -> None:
    assert parse_os_update_status({"running": True, "info": info}).info == expected


@pytest.mark.parametrize("payload", [{"info": "x"}, {"running": "yes"}, {"running": 1}, {"running": None}, [], None])
def test_parse_os_update_status_without_a_running_flag_raises(payload: Any) -> None:
    with pytest.raises(ComexioDataError):
        parse_os_update_status(payload)
