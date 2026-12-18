"""ComexioClient against the in-process fake Comexio server."""

import asyncio
import codecs
import gzip
import json
import logging
import traceback
from collections.abc import Buffer, Iterator
from datetime import timedelta
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import pytest
from aiohttp import web
from aiohttp.streams import StreamReader
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from multidict import CIMultiDict

from aiocomexio import (
    ComexioAuthenticationError,
    ComexioClient,
    ComexioConnectionError,
    ComexioDataError,
    ComexioRequestRejectedError,
    ComexioResponseError,
    IoAddress,
    LiveStates,
    OsUpdate,
    OsUpdateStatus,
    SystemInfo,
    TimeServerSettings,
    session_kwargs,
)
from aiocomexio import client as client_module
from tests.common import load_fixture
from tests.fake_comexio import (
    ADMIN_PATH,
    BUS_WORKLOAD_PATH,
    DASHBOARD_REFRESH_PATH,
    EXTENSION_FIRMWARE_PATH,
    FUNCTION_MODULE_PATH,
    KNX_CATALOG_PATH,
    LOAD_ALL_ELEMENTS_PATH,
    LOAD_ELEMENTS_PATH,
    LOGIN_PAGE,
    LOGIN_PATH,
    PASSWORD,
    SALT,
    SESSION_COOKIE,
    SESSION_VALUE,
    USERNAME,
    FakeComexio,
    Handler,
    json_response,
)

_ELEMENT = {"id": 7, "name": "", "position_x": 0, "position_y": 0}
_CONNECTION = {"input": {"FubElementId": 7, "IOPos": 0}, "output": []}
_PLAN_DELETE_PATH = "/admin/function_function_module/delete/"
_API_PATH = "/api/"


# --- login ---------------------------------------------------------------------------------


async def test_login_sends_rsa_encrypted_password(client: ComexioClient, comexio: FakeComexio) -> None:
    await client.login()

    (form,) = comexio.logins
    assert (form["username"], form["encryption"], form["target"]) == (USERNAME, "rsa", "/board/home/login")
    with_password, without_password = comexio.decrypted_blocks
    nonce = without_password.removeprefix(SALT)
    assert len(nonce) == 20
    assert with_password == f"{SALT}{nonce}{PASSWORD}"
    # The admin page is only served with the session cookie — the login really stuck.
    assert comexio.requests[-1] == ("GET", ADMIN_PATH)


async def test_login_rejected_raises_authentication_error(comexio: FakeComexio, session: aiohttp.ClientSession) -> None:
    client = ComexioClient(comexio.host, USERNAME, "wrong", session=session)

    with pytest.raises(ComexioAuthenticationError):
        await client.login()


async def test_login_with_unencodable_password_fails_before_sending_it(
    comexio: FakeComexio, session: aiohttp.ClientSession
) -> None:
    client = ComexioClient(comexio.host, USERNAME, "pass€", session=session)

    with pytest.raises(ComexioAuthenticationError, match="ISO-8859-1"):
        await client.login()
    assert comexio.logins == []


async def test_login_does_not_reuse_an_earlier_session_cookie(
    logged_in: ComexioClient, comexio: FakeComexio, session: aiohttp.ClientSession
) -> None:
    # Same session, still holding the cookie of the successful login above.
    client = ComexioClient(comexio.host, USERNAME, "wrong", session=session)

    with pytest.raises(ComexioAuthenticationError):
        await client.login()


async def test_login_with_too_long_password_fails_before_sending_it(
    comexio: FakeComexio, session: aiohttp.ClientSession
) -> None:
    # 2048-bit key: 256 - 11 padding bytes, minus salt and nonce, leaves 221 bytes for the password.
    fitting = ComexioClient(comexio.host, USERNAME, "x" * 221, session=session)
    too_long = ComexioClient(comexio.host, USERNAME, "x" * 222, session=session)

    with pytest.raises(ComexioAuthenticationError, match="rejected"):
        await fitting.login()
    with pytest.raises(ComexioAuthenticationError, match="too long.*221 bytes"):
        await too_long.login()
    assert len(comexio.logins) == 1


@pytest.mark.parametrize(
    "keys",
    [
        {"salt": "U2Fseg==", "modulus": "zz", "exponent": "10001"},
        {"modulus": "abc", "exponent": "10001"},
        ["not", "an", "object"],
        {"salt": "U2Fseg==", "modulus": "0", "exponent": "0"},
        # A valid 256-bit key: 32 - 11 bytes cannot even hold salt + nonce.
        {"salt": "U2Fseg==", "modulus": f"{(1 << 255) + 1:x}", "exponent": "10001"},
    ],
)
async def test_login_with_unusable_key_response_raises_data_error(
    client: ComexioClient, comexio: FakeComexio, keys: Any
) -> None:
    comexio.serve_json("POST", LOGIN_PATH, keys)

    with pytest.raises(ComexioDataError):
        await client.login()
    assert comexio.logins == []


def _modulus_openssl_refuses() -> int:
    """The smallest of a few oversized moduli that loads as a key but that OpenSSL refuses to encrypt with.

    OpenSSL refuses moduli beyond 16384 bits today; the limit is OpenSSL's, so a later one may accept more.
    """
    for bits in (16400, 32800, 65600):
        modulus = (1 << bits) + 1
        try:
            key = rsa.RSAPublicNumbers(0x10001, modulus).public_key()
        except ValueError:
            continue  # refused already on load: that is the "no usable RSA key" path, not this one
        try:
            key.encrypt(b"probe", padding.PKCS1v15())
        except ValueError:
            return modulus
    # test_login_with_a_key_the_crypto_library_refuses_raises_data_error still pins the branch then.
    pytest.skip("this cryptography/OpenSSL refuses none of the probed RSA moduli at encrypt() after loading it")


class _KeyTheCryptoLibraryRefuses:
    """Stands in for a public key that loads but that the crypto library refuses to encrypt with."""

    key_size = 2048

    def encrypt(self, message: bytes, padding: Any) -> bytes:
        raise ValueError("Encryption failed")


async def test_login_with_a_key_the_crypto_library_refuses_raises_data_error(
    client: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Independent of OpenSSL's size limit: the served key loads, encrypt() refuses it.
    numbers = SimpleNamespace(RSAPublicNumbers=lambda e, n: SimpleNamespace(public_key=_KeyTheCryptoLibraryRefuses))
    monkeypatch.setattr(client_module, "rsa", numbers)

    with pytest.raises(ComexioDataError, match="crypto library refuses: Encryption failed"):
        await client.login()
    assert comexio.logins == []


async def test_login_with_a_key_openssl_refuses_raises_data_error(client: ComexioClient, comexio: FakeComexio) -> None:
    # The same with the real OpenSSL, as long as it refuses one of the probed sizes.
    modulus = _modulus_openssl_refuses()
    comexio.serve_json("POST", LOGIN_PATH, {"salt": "U2Fseg==", "modulus": f"{modulus:x}", "exponent": "10001"})

    with pytest.raises(ComexioDataError, match="crypto library refuses"):
        await client.login()
    assert comexio.logins == []


async def test_login_key_request_answered_with_login_form_is_a_data_error(
    client: ComexioClient, comexio: FakeComexio
) -> None:
    # Credentials were not even sent yet, so this is no authentication verdict.
    comexio.serve_text("POST", LOGIN_PATH, "<html><form>Anmeldung</form></html>")

    with pytest.raises(ComexioDataError, match="not JSON"):
        await client.login()


async def test_login_check_http_error_raises_response_error(client: ComexioClient, comexio: FakeComexio) -> None:
    original = comexio.routes[("POST", LOGIN_PATH)]

    async def login_then_break_admin(request: web.Request) -> web.StreamResponse:
        comexio.serve_text("GET", ADMIN_PATH, "Internal Server Error", status=500)
        return await original(request)

    comexio.serve("POST", LOGIN_PATH, login_then_break_admin)

    with pytest.raises(ComexioResponseError) as excinfo:
        await client.login()
    assert excinfo.value.status == 500


async def test_login_on_unreachable_server_raises_connection_error(comexio: FakeComexio) -> None:
    host = comexio.host
    await comexio.server.close()

    async with aiohttp.ClientSession(**session_kwargs()) as session:
        client = ComexioClient(host, USERNAME, PASSWORD, session=session)
        with pytest.raises(ComexioConnectionError):
            await client.login()


# --- login alongside other requests ---------------------------------------------------------


# Long enough for a request the gate failed to hold back to reach the fake server.
_SETTLE_SEC = 0.1
# The start of the warning a login logs when it stops waiting for the requests in flight.
_LOGIN_GOES_AHEAD = "Login goes ahead"


def _left_behind_warning(waited: float, in_flight: int) -> str:
    """The full warning a login logs when it stops waiting for the requests in flight."""
    return (
        f"{_LOGIN_GOES_AHEAD} after waiting {waited} s; requests still in flight: {in_flight}, "
        "they may fail as not logged in"
    )


async def _session_check(request: web.Request) -> web.Response:
    """The session check as Comexio answers it: JSON for a logged-in session, else the login form."""
    if request.cookies.get(SESSION_COOKIE) != SESSION_VALUE:
        return web.Response(text=LOGIN_PAGE, content_type="text/html")
    return json_response({"workload": 12})


class _Held:
    """A route that answers through handler only once released, and tells when a request arrived."""

    def __init__(self, handler: Handler) -> None:
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self._handler = handler

    async def __call__(self, request: web.Request) -> web.StreamResponse:
        self.arrived.set()
        await self.release.wait()
        return await self._handler(request)


async def test_a_request_made_during_a_login_waits_for_the_new_session(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    # login() clears the cookie jar first; sent meanwhile, the request would carry no session cookie.
    held_login = _Held(comexio.routes[("POST", LOGIN_PATH)])
    comexio.serve("POST", LOGIN_PATH, held_login)
    comexio.serve("POST", BUS_WORKLOAD_PATH, _session_check)

    login = asyncio.create_task(logged_in.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)
    check = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.sleep(_SETTLE_SEC)
    assert comexio.received_at("POST", BUS_WORKLOAD_PATH) == []  # not sent while the login runs
    held_login.release.set()
    await login

    assert await check is True


async def test_a_login_waits_for_the_requests_in_flight(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    held_check = _Held(_session_check)
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    login_posts = len(comexio.received_at("POST", LOGIN_PATH))

    with caplog.at_level(logging.WARNING):
        check = asyncio.create_task(logged_in.is_logged_in())
        await asyncio.wait_for(held_check.arrived.wait(), 5)
        login = asyncio.create_task(logged_in.login())
        await asyncio.sleep(_SETTLE_SEC)
        assert len(comexio.received_at("POST", LOGIN_PATH)) == login_posts  # the jar stays as it is meanwhile
        held_check.release.set()

        assert await check is True
        await login

    assert len(comexio.received_at("POST", LOGIN_PATH)) == login_posts + 2
    assert _LOGIN_GOES_AHEAD not in caplog.text


async def test_a_cancelled_waiting_login_lets_requests_through(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    held_check = _Held(_session_check)
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    check = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_check.arrived.wait(), 5)
    login = asyncio.create_task(logged_in.login())
    await asyncio.sleep(_SETTLE_SEC)

    login.cancel()
    with pytest.raises(asyncio.CancelledError):
        await login
    held_check.release.set()

    assert await check is True
    async with asyncio.timeout(5):
        assert await logged_in.is_logged_in() is True


async def test_a_request_made_while_a_login_waits_waits_for_the_login_too(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    # A waiting login lets no new request start, or a steady stream of requests could starve it.
    held_check = _Held(_session_check)
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    first = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_check.arrived.wait(), 5)
    login = asyncio.create_task(logged_in.login())
    await asyncio.sleep(_SETTLE_SEC)

    second = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.sleep(_SETTLE_SEC)
    assert len(comexio.received_at("POST", BUS_WORKLOAD_PATH)) == 1
    held_check.release.set()
    await login

    assert (await first, await second) == (True, True)
    checks = [i for i, sent in enumerate(comexio.requests) if sent == ("POST", BUS_WORKLOAD_PATH)]
    logins = [i for i, sent in enumerate(comexio.requests) if sent == ("POST", LOGIN_PATH)]
    assert checks[1] > logins[-1]


async def _logged_in_plan_delete(request: web.Request) -> web.Response:
    """The plan delete as Comexio answers it: confirmed for a logged-in session, else off to the login page."""
    if request.cookies.get(SESSION_COOKIE) != SESSION_VALUE:
        raise web.HTTPFound(LOGIN_PATH)
    raise web.HTTPFound(f"{FUNCTION_MODULE_PATH}?delete=ok")


async def test_a_redirect_answered_request_made_during_a_login_waits_for_it(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    held_login = _Held(comexio.routes[("POST", LOGIN_PATH)])
    comexio.serve("POST", LOGIN_PATH, held_login)
    comexio.serve("GET", _PLAN_DELETE_PATH, _logged_in_plan_delete)

    login = asyncio.create_task(logged_in.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)
    delete = asyncio.create_task(logged_in.delete_function_plan(9))
    await asyncio.sleep(_SETTLE_SEC)
    assert comexio.received_at("GET", _PLAN_DELETE_PATH) == []
    held_login.release.set()
    await login

    await delete  # confirmed, so it carried the new session cookie


async def test_concurrent_logins_run_one_after_the_other(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    # Each login clears the cookie jar, so one running inside the other would break it.
    original = comexio.routes[("POST", LOGIN_PATH)]
    active = peak = 0

    async def counting(request: web.Request) -> web.StreamResponse:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.02)
            return await original(request)
        finally:
            active -= 1

    comexio.serve("POST", LOGIN_PATH, counting)
    comexio.serve("POST", BUS_WORKLOAD_PATH, _session_check)

    async with asyncio.timeout(5):
        await asyncio.gather(logged_in.login(), logged_in.login())

    assert peak == 1
    assert await logged_in.is_logged_in() is True


async def test_a_failed_login_lets_later_requests_and_logins_through(
    comexio: FakeComexio, session: aiohttp.ClientSession
) -> None:
    client = ComexioClient(comexio.host, USERNAME, "wrong", session=session)
    comexio.serve("POST", BUS_WORKLOAD_PATH, _session_check)
    with pytest.raises(ComexioAuthenticationError):
        await client.login()

    async with asyncio.timeout(5):
        assert await client.is_logged_in() is False
        with pytest.raises(ComexioAuthenticationError):
            await client.login()


async def test_a_failed_request_lets_a_later_login_through(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", BUS_WORKLOAD_PATH, "", status=500)
    with pytest.raises(ComexioResponseError):
        await logged_in.is_logged_in()

    async with asyncio.timeout(5):
        await logged_in.login()


async def test_a_login_cancelled_while_it_runs_lets_requests_through(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    held_login = _Held(comexio.routes[("POST", LOGIN_PATH)])
    comexio.serve("POST", LOGIN_PATH, held_login)
    comexio.serve_json("POST", BUS_WORKLOAD_PATH, {"workload": 12})
    login = asyncio.create_task(logged_in.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)

    login.cancel()
    with pytest.raises(asyncio.CancelledError):
        await login
    held_login.release.set()

    async with asyncio.timeout(5):
        assert await logged_in.is_logged_in() is True


async def test_a_login_waits_for_a_stalled_request_only_so_long(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A request stalled without a session timeout must not hold up the login and everything behind it.
    monkeypatch.setattr(client_module, "_LOGIN_WAIT_FOR_REQUESTS_SEC", 0.1)
    held_check = _Held(_session_check)
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    check = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_check.arrived.wait(), 5)

    caplog.set_level(logging.WARNING)
    async with asyncio.timeout(5):
        await logged_in.login()
    assert caplog.messages == [_left_behind_warning(0.1, 1)]

    # The next login does not wait for the request left behind again, with whatever bound.
    monkeypatch.setattr(client_module, "_LOGIN_WAIT_FOR_REQUESTS_SEC", 10.0)
    async with asyncio.timeout(1):
        await logged_in.login()

    # A request started after that still counts, and the one left behind ending does not cancel it out.
    held_later = _Held(_session_check)
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_later)
    later = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_later.arrived.wait(), 5)
    held_check.release.set()
    assert await check is True  # sent with the old session cookie, which the fake still accepts
    monkeypatch.setattr(client_module, "_LOGIN_WAIT_FOR_REQUESTS_SEC", 0.1)
    caplog.clear()
    async with asyncio.timeout(5):
        await logged_in.login()
    assert caplog.messages == [_left_behind_warning(0.1, 1)]

    held_later.release.set()
    assert await later is True
    caplog.clear()
    async with asyncio.timeout(1):
        await logged_in.login()
    assert _LOGIN_GOES_AHEAD not in caplog.text
    assert await logged_in.is_logged_in() is True


async def test_a_login_that_stalls_gives_up_and_lets_requests_through(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every request waits while a login runs, so a stalled login must end on its own.
    monkeypatch.setattr(client_module, "_LOGIN_TIMEOUT_SEC", 0.5)  # leaves room for the steps before the held one
    held_login = _Held(comexio.routes[("POST", LOGIN_PATH)])
    comexio.serve("POST", LOGIN_PATH, held_login)
    comexio.serve_json("POST", BUS_WORKLOAD_PATH, {"workload": 12})

    login = asyncio.create_task(logged_in.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)  # stalled in the login request itself
    queued = asyncio.create_task(logged_in.is_logged_in())
    async with asyncio.timeout(5):
        with pytest.raises(ComexioConnectionError, match="took longer than 0.5 s"):
            await login
        assert not queued.done()  # it waited behind the login, so it cannot have its answer yet
        assert await queued is True  # released by the give-up, the held login still has not answered

    held_login.release.set()
    async with asyncio.timeout(5):
        assert await logged_in.is_logged_in() is True


async def test_the_login_bound_leaves_out_the_wait_for_requests_in_flight(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the login itself is bounded: one queued behind a slow request must not fail for the queueing.
    monkeypatch.setattr(client_module, "_LOGIN_TIMEOUT_SEC", 0.5)
    held_check = _Held(_session_check)
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    check = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_check.arrived.wait(), 5)
    login = asyncio.create_task(logged_in.login())

    await asyncio.sleep(0.8)
    held_check.release.set()
    async with asyncio.timeout(5):
        await login
    assert await check is True


@pytest.mark.parametrize("api_username", ["api", ""], ids=["basic_auth", "no_api_credentials"])
async def test_an_api_write_made_during_a_login_waits_for_it(
    comexio: FakeComexio, session: aiohttp.ClientSession, api_username: str
) -> None:
    # Basic Auth or not, the answer may set a cookie in the jar the login renews.
    client = ComexioClient(
        comexio.host, USERNAME, PASSWORD, session=session, api_username=api_username, api_password=PASSWORD
    )
    await client.login()
    held_login = _Held(comexio.routes[("POST", LOGIN_PATH)])
    comexio.serve("POST", LOGIN_PATH, held_login)
    comexio.serve_text("GET", _API_PATH, "1")

    login = asyncio.create_task(client.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)
    write = asyncio.create_task(client.set_marker_value(5, 1))
    await asyncio.sleep(_SETTLE_SEC)
    assert comexio.received_at("GET", _API_PATH) == []
    held_login.release.set()
    await login
    await write
    sent = comexio.requests
    assert sent.count(("GET", _API_PATH)) == 1
    assert sent.index(("GET", _API_PATH)) > max(i for i, req in enumerate(sent) if req == ("POST", LOGIN_PATH))


async def test_request_timeout_raises_connection_error(comexio: FakeComexio) -> None:
    async def slow(_request: web.Request) -> web.Response:
        await asyncio.sleep(1)
        return web.Response(text="late")

    comexio.serve("GET", ADMIN_PATH, slow)

    async with aiohttp.ClientSession(**session_kwargs(timeout=0.1)) as s:
        client = ComexioClient(comexio.host, USERNAME, PASSWORD, session=s)
        with pytest.raises(ComexioConnectionError):
            await client.get_raw_config()


def test_plain_http_warning_only_for_non_local_hosts_and_only_once(caplog: pytest.LogCaptureFixture) -> None:
    session: Any = object()  # never used: only the warning is exercised
    remote = ComexioClient("comexio.example.com", USERNAME, PASSWORD, session=session)
    local = ComexioClient("192.168.0.5", USERNAME, PASSWORD, session=session)

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        remote._warn_plain_http()
        remote._warn_plain_http()
        local._warn_plain_http()

    (record,) = caplog.records
    assert "plain HTTP" in record.message
    assert record.args == ("comexio.example.com",)


# --- config scraping -----------------------------------------------------------------------


async def test_get_raw_config_scrapes_both_pages(logged_in: ComexioClient) -> None:
    config = await logged_in.get_raw_config()

    assert config.variables["FubModules"]["2"]["1"]["Name"] == "Licht, Wohnen"
    assert "Broken" not in config.variables
    assert config.io_types == {"1": {"binary": True, "min": 0, "max": 1, "unit": ""}}
    assert config.io_input_types == {"1": {"input": True}}
    assert config.comexio_version == "11.0.2"


async def test_get_raw_config_http_error_raises_response_error(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, "Bad Gateway", status=502)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    assert excinfo.value.status == 502
    assert excinfo.value.body == "Bad Gateway"
    assert str(excinfo.value).endswith("failed: HTTP 502: Bad Gateway")


async def test_response_error_carries_a_capped_one_line_body_excerpt(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    page = "<h1>Error</h1>\n\n  Check failed:   element 5/113\n" + "x" * 1000
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, page, status=500)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    body = excinfo.value.body
    assert body is not None
    assert body.startswith("<h1>Error</h1> Check failed: element 5/113 xxx")
    assert len(body) == 500
    assert body.endswith("...")


async def test_response_error_body_of_exactly_the_cap_is_not_cut(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, "y" * 500, status=500)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    assert excinfo.value.body == "y" * 500


async def test_response_error_body_one_over_the_cap_is_cut_to_the_cap(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, "y" * 501, status=500)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    assert excinfo.value.body == "y" * 497 + "..."


async def test_error_page_that_breaks_off_still_reports_the_status(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    async def broken_error_page(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=500)
        resp.content_length = 1000
        await resp.prepare(request)
        await resp.write(b"partial")
        assert request.transport is not None
        request.transport.close()
        return resp

    comexio.serve("GET", FUNCTION_MODULE_PATH, broken_error_page)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    assert excinfo.value.status == 500
    assert excinfo.value.body is None


async def test_response_error_without_body_keeps_the_plain_message(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, " \n ", status=500)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    assert excinfo.value.body is None
    assert str(excinfo.value).endswith("failed: HTTP 500")


async def test_get_raw_config_on_expired_session_raises_authentication_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, "<html><form>Anmeldung</form></html>")

    with pytest.raises(ComexioAuthenticationError, match="login form"):
        await logged_in.get_raw_config()


async def test_get_raw_config_marker_named_like_the_login_form_is_no_login_page(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    modules = {"2": {"1": {"Name": "Anmeldung"}}}
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, f"<script>var $FubModules = {json.dumps(modules)};</script>")

    config = await logged_in.get_raw_config()

    assert config.variables["FubModules"] == modules


async def test_get_raw_config_undecodable_page_raises_data_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    async def broken(_request: web.Request) -> web.Response:
        return web.Response(body=b"\xff\xfe<html>", content_type="text/html", charset="utf-8")

    comexio.serve("GET", FUNCTION_MODULE_PATH, broken)

    with pytest.raises(ComexioDataError, match="not valid utf-8"):
        await logged_in.get_raw_config()


_SMALL_CAP = 4096
_ENDLESS_LIMIT = 64 * 1024 * 1024  # an "endless" answer ends here, so a client without a cap fails instead of hanging


def _serve_bytes(comexio: FakeComexio, body: bytes, content_type: str = "text/html; charset=utf-8") -> None:
    async def handler(_request: web.Request) -> web.Response:
        return web.Response(body=body, headers={"Content-Type": content_type})

    comexio.serve("GET", FUNCTION_MODULE_PATH, handler)


def _serve_bytes_with_encoding(comexio: FakeComexio, body: bytes, *encodings: str, status: int = 200) -> None:
    """Serve body with one Content-Encoding header line per entry of encodings."""

    async def handler(_request: web.Request) -> web.Response:
        headers = CIMultiDict([("Content-Type", "text/html; charset=utf-8")])
        for encoding in encodings:
            headers.add("Content-Encoding", encoding)
        return web.Response(body=body, status=status, headers=headers)

    comexio.serve("GET", FUNCTION_MODULE_PATH, handler)


_FAILING_CODEC = "failing-codec"


def _failing_codec_search(name: str) -> codecs.CodecInfo | None:
    """A codec that passes the charset probe but whose decoder raises a plain UnicodeError, whatever errors says."""
    if name != "failing_codec":  # codecs.lookup hands the search functions the name with underscores
        return None

    def decode(_data: Buffer, _errors: str = "strict", /) -> tuple[str, int]:
        raise UnicodeError("this codec decodes nothing")

    def encode(_text: str, _errors: str = "strict", /) -> tuple[bytes, int]:
        return b"", 0

    return codecs.CodecInfo(encode, decode, name=_FAILING_CODEC)


@pytest.fixture
def failing_codec() -> Iterator[str]:
    codecs.register(_failing_codec_search)
    yield _FAILING_CODEC
    codecs.unregister(_failing_codec_search)


async def _error_page_in_a_failing_codec(_request: web.Request) -> web.Response:
    return web.Response(
        body="Küche".encode(), status=500, headers={"Content-Type": f"text/html; charset={_FAILING_CODEC}"}
    )


async def test_request_text_answer_of_exactly_the_cap_is_read(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_RESPONSE_MAX_BYTES", _SMALL_CAP)
    _serve_bytes(comexio, b"x" * _SMALL_CAP)

    text = await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")

    assert text == "x" * _SMALL_CAP


async def test_request_text_answer_one_byte_over_the_cap_raises_data_error(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_RESPONSE_MAX_BYTES", _SMALL_CAP)
    _serve_bytes(comexio, b"x" * (_SMALL_CAP + 1))

    with pytest.raises(ComexioDataError, match=f"page: response is longer than {_SMALL_CAP} bytes"):
        await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")


def _data_locals_of_response_text_frame(error: BaseException) -> dict[str, bytes]:
    """The locals of the _response_text frame in the traceback of the error that hold bytes, by name."""
    frames = [frame for frame, _ in traceback.walk_tb(error.__traceback__) if frame.f_code.co_name == "_response_text"]
    assert len(frames) == 1
    return {
        name: bytes(value)
        for name, value in frames[0].f_locals.items()
        if isinstance(value, bytes | bytearray) and value
    }


@pytest.mark.parametrize(
    ("body", "content_type", "message"),
    [
        pytest.param(b"x" * (_SMALL_CAP + 1), "text/html; charset=utf-8", "response is longer than", id="over the cap"),
        pytest.param(b"x" * 10 + b"\xff", "text/html; charset=ascii", "response is not valid ascii", id="undecodable"),
    ],
)
async def test_response_text_failure_leaves_no_body_in_the_frame_locals(
    logged_in: ComexioClient,
    comexio: FakeComexio,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    content_type: str,
    message: str,
) -> None:
    monkeypatch.setattr(client_module, "_RESPONSE_MAX_BYTES", _SMALL_CAP)
    _serve_bytes(comexio, body, content_type)

    with pytest.raises(ComexioDataError, match=message) as caught:
        await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")

    # The frame stays in the traceback with its locals: a page with a secret in it would stay in reach.
    assert _data_locals_of_response_text_frame(caught.value) == {}


def test_response_text_body_check_sees_the_bytes_of_a_frame_that_holds_them() -> None:
    # The positive control of the test above: the helper finds bytes in a frame of that name that does not empty them.
    def _response_text() -> None:
        body = bytearray(b"secret page")
        raise ComexioDataError(str(len(body)))

    with pytest.raises(ComexioDataError) as caught:
        _response_text()

    assert _data_locals_of_response_text_frame(caught.value) == {"body": b"secret page"}


async def test_response_text_failure_after_the_read_leaves_no_body_in_the_frame_locals(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An error raised after the body was read (here by the encoding lookup) empties the frame as well.
    def failing(_resp: object) -> str:
        raise ComexioDataError("no encoding")

    monkeypatch.setattr(client_module, "_text_encoding", failing)
    _serve_bytes(comexio, b"secret page")

    with pytest.raises(ComexioDataError) as caught:
        await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")

    assert str(caught.value) == "no encoding"
    assert _data_locals_of_response_text_frame(caught.value) == {}


@pytest.mark.parametrize("method_name", ["_request_text", "_request_redirect"])
async def test_endless_answer_raises_instead_of_filling_memory(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch, method_name: str
) -> None:
    monkeypatch.setattr(client_module, "_RESPONSE_MAX_BYTES", _SMALL_CAP)
    sent = 0

    async def endless(request: web.Request) -> web.StreamResponse:
        nonlocal sent
        resp = web.StreamResponse(headers={"Content-Type": "text/html; charset=utf-8"})
        await resp.prepare(request)  # no Content-Length: only the byte cap can end this
        try:
            while sent < _ENDLESS_LIMIT:
                await resp.write(b"x" * 1024)
                sent += 1024
        except ConnectionError:  # reset or aborted: the client closed the connection
            pass
        return resp

    comexio.serve("GET", FUNCTION_MODULE_PATH, endless)
    request = getattr(logged_in, method_name)

    with pytest.raises(ComexioDataError, match="longer than"):
        await request("GET", FUNCTION_MODULE_PATH, what="page")
    assert sent > _SMALL_CAP  # the server did offer more than the cap
    assert sent < _ENDLESS_LIMIT  # and the client stopped on its own, back-pressure kept the server from finishing


@pytest.fixture
def body_reads(monkeypatch: pytest.MonkeyPatch) -> list[StreamReader]:
    """Every response body the client reads from now on, once each, to show a refused answer is not read at all."""
    streams: list[StreamReader] = []  # the objects, not their ids: a freed stream's id can come back
    client_streams: list[
        StreamReader
    ] = []  # only these count: the fake server in this process reads request bodies with the same class
    real_start = aiohttp.ClientResponse.start

    async def start(self: aiohttp.ClientResponse, connection: Any) -> aiohttp.ClientResponse:
        response = await real_start(self, connection)
        client_streams.append(response.content)
        return response

    monkeypatch.setattr(aiohttp.ClientResponse, "start", start)

    def note(stream: StreamReader) -> None:
        if any(stream is client for client in client_streams) and all(stream is not seen for seen in streams):
            streams.append(stream)

    def counting(name: str) -> None:
        real = getattr(StreamReader, name)

        async def counted(self: StreamReader, *args: Any) -> Any:
            note(self)
            return await real(self, *args)

        monkeypatch.setattr(StreamReader, name, counted)

    def counting_nowait(self: StreamReader, *args: Any) -> Any:  # the one way to take bytes that is no coroutine
        note(self)
        return real_read_nowait(self, *args)

    real_read_nowait = StreamReader.read_nowait
    monkeypatch.setattr(StreamReader, "read_nowait", counting_nowait)
    for method in ("read", "readany", "readchunk", "readline", "readuntil", "readexactly"):  # every coroutine
        counting(method)
    return streams


async def test_body_reads_spy_sees_the_read_of_an_ordinary_answer(
    logged_in: ComexioClient, comexio: FakeComexio, body_reads: list[StreamReader]
) -> None:
    _serve_bytes(comexio, b"x" * 10)

    await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")

    assert len(body_reads) == 1  # the positive control of every `assert not body_reads` below


_COMPRESSED = [
    pytest.param(("gzip",), "gzip", id="gzip"),
    pytest.param(("deflate",), "deflate", id="deflate"),
    pytest.param(("br",), "br", id="brotli"),
    pytest.param(("GZIP",), "GZIP", id="upper-case"),
    pytest.param(("identity, gzip",), "gzip", id="identity-then-gzip-in-one-line"),
    pytest.param(("identity", "gzip"), "gzip", id="identity-then-gzip-in-two-lines"),
    pytest.param(("gzip", "identity"), "gzip", id="gzip-then-identity-in-two-lines"),
    pytest.param(("identity, gzip, br",), "gzip", id="the-first-coding-is-named"),
    pytest.param(("zstd",), "zstd", id="zstd"),
    pytest.param(("compress",), "compress", id="any-other-coding"),
]


@pytest.mark.parametrize("method_name", ["_request_text", "_request_redirect"])
@pytest.mark.parametrize(("encodings", "coding"), _COMPRESSED)
async def test_compressed_answer_is_refused_unread(
    logged_in: ComexioClient,
    comexio: FakeComexio,
    body_reads: list[StreamReader],
    method_name: str,
    encodings: tuple[str, ...],
    coding: str,
) -> None:
    _serve_bytes_with_encoding(comexio, gzip.compress(b"x" * 1024), *encodings)
    request = getattr(logged_in, method_name)
    body_reads.clear()

    with pytest.raises(ComexioDataError, match=f"page: the answer came '{coding}'-encoded, not unencoded"):
        await request("GET", FUNCTION_MODULE_PATH, what="page")
    assert not body_reads  # refused before any byte of the body was taken from the stream


async def test_compressed_login_form_is_a_data_error_not_an_expired_session(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    login_form = f"<form>{client_module._LOGIN_FORM_SUBMIT_MARKER}</form>".encode()
    _serve_bytes_with_encoding(comexio, gzip.compress(login_form), "gzip")

    with pytest.raises(ComexioDataError, match="'gzip'-encoded"):
        await logged_in._request_redirect("GET", FUNCTION_MODULE_PATH, what="action")


@pytest.mark.parametrize("encodings", [("identity",), ("Identity",), (" identity ",), ("identity,",), ("identity", "")])
async def test_answer_declared_identity_encoded_is_read(
    logged_in: ComexioClient, comexio: FakeComexio, encodings: tuple[str, ...]
) -> None:
    _serve_bytes_with_encoding(comexio, b"plain", *encodings)

    assert await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page") == "plain"
    with pytest.raises(ComexioRequestRejectedError, match="was not confirmed: 'plain'"):
        await logged_in._request_redirect("GET", FUNCTION_MODULE_PATH, what="action")  # read, not refused


async def test_compressed_login_form_with_an_error_status_is_a_status_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    login_form = f"<form>{client_module._LOGIN_FORM_SUBMIT_MARKER}</form>".encode()
    _serve_bytes_with_encoding(comexio, gzip.compress(login_form), "gzip", status=401)

    with pytest.raises(ComexioResponseError) as raised:  # not ComexioAuthenticationError: it is not read
        await logged_in._request_redirect("GET", FUNCTION_MODULE_PATH, what="action")

    assert raised.value.status == HTTPStatus.UNAUTHORIZED


async def test_login_does_not_read_the_answer_of_its_own_post(
    client: ComexioClient, comexio: FakeComexio, body_reads: list[StreamReader]
) -> None:
    await client._request_json("POST", LOGIN_PATH, what="keys", data={"login_keys": "true"})
    await client._request_text("GET", ADMIN_PATH, what="admin page")
    reads_of_a_login = len(body_reads)  # the two answers login() reads, nothing of the credentials POST
    assert reads_of_a_login  # the spy sees reads at all
    real_login = comexio._login
    served: list[bool] = []

    async def endless_compressed_login_answer(request: web.Request) -> web.StreamResponse:
        response = await real_login(request)
        if (await request.post()).get("login_keys") == "true":
            return response
        served.append(True)
        answer = web.StreamResponse(headers={"Content-Encoding": "gzip"})
        answer.set_cookie(SESSION_COOKIE, SESSION_VALUE)
        await answer.prepare(request)
        try:
            for _ in range(_ENDLESS_LIMIT // 1024):  # compressed and (up to the limit) endless
                await answer.write(b"x" * 1024)
        except ConnectionError:  # the client closed the connection without reading the answer
            pass
        return answer

    comexio.serve("POST", LOGIN_PATH, endless_compressed_login_answer)
    body_reads.clear()

    await client.login()  # the admin page is the verdict, the answer of the POST is not read

    assert served == [True]  # the credentials POST got the compressed, endless answer
    assert len(body_reads) == reads_of_a_login


@pytest.mark.parametrize("method_name", ["_request_text", "_request_redirect"])
async def test_compressed_error_page_still_reports_its_status_and_names_the_coding(
    logged_in: ComexioClient, comexio: FakeComexio, body_reads: list[StreamReader], method_name: str
) -> None:
    _serve_bytes_with_encoding(comexio, gzip.compress(b"Kueche"), "gzip", status=500)
    request = getattr(logged_in, method_name)
    body_reads.clear()

    with pytest.raises(ComexioResponseError) as raised:
        await request("GET", FUNCTION_MODULE_PATH, what="page")

    assert raised.value.status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert raised.value.body == "('gzip'-encoded body not read)"  # the compressed bytes are not read as text
    assert not body_reads  # and not read at all


async def test_request_redirect_answer_over_the_cap_raises_data_error(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_RESPONSE_MAX_BYTES", _SMALL_CAP)
    _serve_bytes(comexio, b"x" * (_SMALL_CAP + 1))

    with pytest.raises(ComexioDataError, match="longer than"):
        await logged_in._request_redirect("GET", FUNCTION_MODULE_PATH, what="action")


_ESCAPED = rb"K\u00fcche \n"  # what unicode_escape would turn into "Küche" and a line feed


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        ("text/html; charset=iso-8859-1", "Küche".encode("iso-8859-1"), "Küche"),
        ("text/html", "Küche".encode(), "Küche"),  # no charset: UTF-8, like aiohttp's default fallback
        ("text/html; charset=no-such-codec", "Küche".encode(), "Küche"),
        ("text/html; charset=utf-16", "Küche".encode("utf-16"), "Küche"),  # a text codec that rejects a lone byte
        ("text/html; charset=hex", "Küche".encode(), "Küche"),  # a codec that is no text encoding
        ("text/html; charset=undefined", "Küche".encode(), "Küche"),  # a codec that refuses every input
        ("text/html; charset=zlib", "Küche".encode(), "Küche"),  # a bytes-to-bytes codec: LookupError, not TypeError
        ("text/html; charset=base64_codec", "Küche".encode(), "Küche"),  # the long names of those codecs too
        ("text/html; charset=rot_13", "Küche".encode(), "Küche"),  # a str-to-str codec: LookupError too
        # codecs that transform the page instead of reading it: a declared one counts as undeclared
        ("text/html; charset=unicode_escape", _ESCAPED, _ESCAPED.decode()),
        ("text/html; charset=raw_unicode_escape", _ESCAPED, _ESCAPED.decode()),
        ("text/html; charset=punycode", "Küche".encode(), "Küche"),
        ("text/html; charset=idna", b"xn--kche-0ra", "xn--kche-0ra"),  # would read as the label "küche"
        ("application/json", "Küche".encode(), "Küche"),
    ],
)
async def test_request_text_decodes_with_the_declared_charset_or_utf8(
    logged_in: ComexioClient, comexio: FakeComexio, content_type: str, body: bytes, expected: str
) -> None:
    _serve_bytes(comexio, body, content_type)

    assert await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page") == expected


async def test_request_text_undecodable_answer_names_the_declared_codec(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    _serve_bytes(comexio, b"\xff", "text/html; charset=ascii")

    with pytest.raises(ComexioDataError, match="page: response is not valid ascii") as caught:
        await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")

    # The UnicodeDecodeError holds the whole body: it is not chained to the error.
    assert (caught.value.__cause__, caught.value.__context__) == (None, None)


@pytest.mark.parametrize("method", ["_request_text", "_request_redirect"])
async def test_codec_that_fails_even_with_replace_is_a_data_error(
    logged_in: ComexioClient, comexio: FakeComexio, failing_codec: str, method: str
) -> None:
    _serve_bytes(comexio, "Küche".encode(), f"text/html; charset={failing_codec}")
    request = getattr(logged_in, method)

    with pytest.raises(ComexioDataError, match=f"page: response is not valid {failing_codec}"):
        await request("GET", FUNCTION_MODULE_PATH, what="page")


@pytest.mark.usefixtures("failing_codec")
async def test_error_page_in_a_codec_that_fails_still_reports_the_status(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve("GET", FUNCTION_MODULE_PATH, _error_page_in_a_failing_codec)

    with pytest.raises(ComexioResponseError) as excinfo:
        await logged_in.get_raw_config()
    assert excinfo.value.status == 500
    assert excinfo.value.body == "Küche"


async def test_request_text_character_split_over_two_chunks_is_decoded_whole(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_chunk_read = asyncio.Event()  # the second half is only sent once the client holds the first, on any machine
    real_read = StreamReader.read

    async def noting_read(self: StreamReader, *args: Any) -> bytes:
        chunk = await real_read(self, *args)
        if chunk.endswith(b"\xc3"):  # the client took "K" and the first byte of "ü" alone
            first_chunk_read.set()
        return chunk

    monkeypatch.setattr(StreamReader, "read", noting_read)

    async def split_umlaut(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/html; charset=utf-8"})
        await resp.prepare(request)
        await resp.write(b"K\xc3")  # the first byte of the two of "ü"
        await asyncio.wait_for(first_chunk_read.wait(), timeout=30)
        await resp.write(b"\xbcche")
        return resp

    comexio.serve("GET", FUNCTION_MODULE_PATH, split_umlaut)

    try:
        assert await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page") == "Küche"
    finally:
        first_chunk_read.set()  # releases the handler when the client never read the first half, so it ends at once


async def test_request_redirect_undecodable_answer_is_not_a_confirmation(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    _serve_bytes(comexio, b"\xff\xfeNope")

    with pytest.raises(ComexioRequestRejectedError, match="not confirmed"):
        await logged_in._request_redirect("GET", FUNCTION_MODULE_PATH, what="action")


async def test_request_redirect_login_form_with_a_foreign_byte_is_an_expired_session(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    _serve_bytes(comexio, LOGIN_PAGE.encode() + b"\xff")

    with pytest.raises(ComexioAuthenticationError, match="login form"):
        await logged_in._request_redirect("GET", FUNCTION_MODULE_PATH, what="action")


@pytest.mark.parametrize("method", ["_request_text", "_request_redirect"])
async def test_success_answer_that_breaks_off_is_a_connection_error(
    logged_in: ComexioClient, comexio: FakeComexio, method: str
) -> None:
    async def broken_page(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/html; charset=utf-8"})
        resp.content_length = 1000
        await resp.prepare(request)
        await resp.write(b"partial")
        assert request.transport is not None
        request.transport.close()
        return resp

    comexio.serve("GET", FUNCTION_MODULE_PATH, broken_page)
    request = getattr(logged_in, method)

    with pytest.raises(ComexioConnectionError):
        await request("GET", FUNCTION_MODULE_PATH, what="page")


async def test_request_text_session_still_works_after_an_answer_over_the_cap(
    logged_in: ComexioClient, comexio: FakeComexio, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "_RESPONSE_MAX_BYTES", _SMALL_CAP)
    refused = asyncio.Event()  # the answer stays open until the client has refused it, however slow the machine is

    async def announces_far_more(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "text/html; charset=utf-8"})
        resp.content_length = 10_000_000  # the client must not wait for what the header promises
        await resp.prepare(request)
        await resp.write(b"x" * (_SMALL_CAP + 1))
        await asyncio.wait_for(refused.wait(), timeout=30)
        return resp

    comexio.serve("GET", FUNCTION_MODULE_PATH, announces_far_more)

    try:
        with pytest.raises(ComexioDataError, match="longer than"):
            await logged_in._request_text("GET", FUNCTION_MODULE_PATH, what="page")
    finally:
        refused.set()  # also when the client did not refuse: the handler must not hold the teardown
    assert "ioTypes" in await logged_in._request_text("GET", ADMIN_PATH, what="admin")  # not stuck on the unread rest


async def test_fetch_marker_titles(logged_in: ComexioClient) -> None:
    assert await logged_in.fetch_marker_titles() == {1: "Licht, Wohnen"}


async def test_fetch_marker_titles_without_fub_modules_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, "<html><script>var $Fubs = {};</script></html>")

    with pytest.raises(ComexioDataError, match="FubModules"):
        await logged_in.fetch_marker_titles()


async def test_fetch_marker_titles_skips_malformed_entries(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    modules = {"2": {"1": {"Name": "Licht"}, "x": {"Name": "bad id"}, "3": None, "4": "not an object"}}
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, f"<script>var $FubModules = {json.dumps(modules)};</script>")

    assert await logged_in.fetch_marker_titles() == {1: "Licht", 3: ""}


async def test_fetch_marker_titles_caps_a_long_malformed_key_in_the_warning(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    key = "k" * 1000
    modules = {"2": {"1": {"Name": "Licht"}, key: {"Name": "bad id"}}}
    comexio.serve_text("GET", FUNCTION_MODULE_PATH, f"<script>var $FubModules = {json.dumps(modules)};</script>")

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.fetch_marker_titles() == {1: "Licht"}

    (warning,) = caplog.records
    assert warning.getMessage() == f"Skipping malformed marker entry {repr(key)[:200]}..."


async def test_get_knx_dpt_catalog(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text(
        "GET",
        KNX_CATALOG_PATH,
        '<script>var $KnxPoints = {"1": {"KnxDeviceId": 2}}; var $KnxDpt = {"3": {"KnxBaseTypeId": 9}};</script>',
    )

    catalog = await logged_in.get_knx_dpt_catalog()

    assert catalog == {"KnxPoints": {"1": {"KnxDeviceId": 2}}, "KnxDpt": {"3": {"KnxBaseTypeId": 9}}}


async def test_get_knx_dpt_catalog_without_data_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", KNX_CATALOG_PATH, "<html>changed page</html>")

    with pytest.raises(ComexioDataError):
        await logged_in.get_knx_dpt_catalog()


async def test_get_knx_dpt_catalog_on_expired_session_raises_authentication_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("GET", KNX_CATALOG_PATH, "<html><form>Anmeldung</form></html>")

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_knx_dpt_catalog()


# --- live values ---------------------------------------------------------------------------


async def test_get_live_states_splits_markers_and_knx(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    received: dict[str, Any] = {}

    async def refresh(request: web.Request) -> web.Response:
        received.update(json.loads(str((await request.post())["json"])))
        return json_response(
            {"result": {"1": {"value": 1}, "2": {"value": 0}, "knxIo_11_1": {"value": 21.5}, "messages": []}}
        )

    comexio.serve("POST", DASHBOARD_REFRESH_PATH, refresh)

    states = await logged_in.get_live_states(2, knx_max_id=1)

    assert states == LiveStates(markers={"1": {"value": 1}, "2": {"value": 0}}, knx={"1": {"value": 21.5}})
    assert received == {
        "1": {"action": "get", "MarkerName": "M1"},
        "2": {"action": "get", "MarkerName": "M2"},
        "knxIo_11_1": {"action": "get", "KnxIo": "K1", "Unit": "any"},
        "messages": {"action": "messages"},
    }


@pytest.mark.parametrize("payload", [{"error": "x"}, {"result": []}, ["result"]])
async def test_get_live_states_without_result_object_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.get_live_states(1)


async def test_get_live_states_non_json_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", DASHBOARD_REFRESH_PATH, "<html>error</html>")

    with pytest.raises(ComexioDataError, match="not JSON"):
        await logged_in.get_live_states(1)


async def test_get_live_states_on_expired_session_raises_authentication_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("POST", DASHBOARD_REFRESH_PATH, "<html><form>Anmeldung</form></html>")

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_live_states(1)


async def test_get_io_live_states_sends_prefixed_io_keys_in_own_request(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    """Answers as observed live; IO 1 and marker 1 share a number, so only "io_1" may count."""
    comexio.serve_json(
        "POST",
        DASHBOARD_REFRESH_PATH,
        {"result": {"io_1": "74", "1": "5", "io_12": "0", "io_13": "9.96078", "io_21": " 21,5 "}},
    )

    states = await logged_in.get_io_live_states(
        [IoAddress(1, "1"), IoAddress(1, "12"), IoAddress(1, "13"), IoAddress(2, "21"), IoAddress(1, "12")]
    )

    assert states == {"1": "74", "12": "0", "13": "9.96078", "21": "21.5"}
    (request,) = comexio.received_at("POST", DASHBOARD_REFRESH_PATH)
    assert json.loads(request.form["json"]) == {
        "io_1": {"action": "get", "ExtId": 1, "IOId": "1"},
        "io_12": {"action": "get", "ExtId": 1, "IOId": "12"},
        "io_13": {"action": "get", "ExtId": 1, "IOId": "13"},
        "io_21": {"action": "get", "ExtId": 2, "IOId": "21"},
    }


@pytest.mark.parametrize(
    "answer",
    [None, "", "  ", "0:not_found", "12:not_found", "Warning: x", "nan", "inf", True, {"value": 1}, []]
    + [
        "1_0",
        "1e3",
        "1.5E-2",
        "1 0",
        "+",
        "1,",
        ".5",
        "1.2.3",
        "٣",
        "1٣",
        "٣,٥",
        "２１",
        "-inf",
        float("inf"),
        float("nan"),
    ],
)
async def test_get_io_live_states_leaves_out_non_numeric_answers(
    logged_in: ComexioClient, comexio: FakeComexio, answer: Any
) -> None:
    """No number is no value — never 0: a caller must keep its last known value."""
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": answer, "io_2": 1.5, "io_4": 0}})

    assert await logged_in.get_io_live_states(
        [IoAddress(1, "1"), IoAddress(1, "2"), IoAddress(1, "3"), IoAddress(1, "4")]
    ) == {"2": "1.5", "4": "0"}


async def test_get_io_live_states_without_ios_sends_nothing(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    assert await logged_in.get_io_live_states([]) == {}
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


@pytest.mark.parametrize(
    ("ios", "match"),
    [
        ([(True, "1")], "integers"),
        ([(1.0, "1")], "integers"),
        ([(None, "1")], "integers"),
        ([(1, 1)], "strings"),
        (["12"], "IoAddress"),
        ([[1, "5"]], "IoAddress"),
        ([(1, "5", "x")], "IoAddress"),
    ],
)
async def test_get_io_live_states_rejects_wrong_id_types(
    logged_in: ComexioClient, comexio: FakeComexio, ios: list[Any], match: str
) -> None:
    with pytest.raises(TypeError, match=match):
        await logged_in.get_io_live_states(ios)
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


@pytest.mark.parametrize("ext_id", ["x", "", "1.5", "-1", " 1", "٣"])
async def test_get_io_live_states_rejects_non_integer_ext_id_strings(
    logged_in: ComexioClient, comexio: FakeComexio, ext_id: str
) -> None:
    ios = [IoAddress(ext_id, "1")]
    with pytest.raises(ValueError, match="integer string"):
        await logged_in.get_io_live_states(ios)
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


async def test_get_io_live_states_rejects_negative_int_ext_id(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    # The int must not get further than its string form "-1", which is refused as no integer string.
    ios = [IoAddress(-1, "1")]
    with pytest.raises(ValueError, match="must not be negative"):
        await logged_in.get_io_live_states(ios)
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


async def test_get_io_live_states_same_io_with_two_ext_ids_raises_before_any_request(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    ios = [IoAddress(1, "5"), IoAddress(2, "5")]
    with pytest.raises(ValueError, match=r"IO '5' is given with two different extension ids"):
        await logged_in.get_io_live_states(ios)
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


async def test_get_io_live_states_validation_errors_escape_the_io_id(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    # A caller-supplied IO id must not put a raw line break into a logged exception.
    ios = [IoAddress("x", "a\nforged")]
    with pytest.raises(ValueError) as excinfo:
        await logged_in.get_io_live_states(ios)
    assert "\n" not in str(excinfo.value)
    assert r"ext_id['a\nforged']" in str(excinfo.value)


async def test_get_io_live_states_non_ascii_digit_sentinel_is_unexpected(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    # Comexio's sentinel carries ASCII digits; "٣:not_found" (Arabic-Indic 3) is no sentinel.
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": "٣:not_found"}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1")]) == {}

    (warning,) = caplog.records
    assert "Dropped 1 unexpected IO live answers" in warning.getMessage()


async def test_get_io_live_states_accepts_a_plain_tuple_at_runtime(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_5": "7"}})
    ios: list[Any] = [(1, "5")]  # IoAddress is a tuple; untyped callers may still pass (ext_id, io_id)

    assert await logged_in.get_io_live_states(ios) == {"5": "7"}
    (request,) = comexio.received_at("POST", DASHBOARD_REFRESH_PATH)
    assert json.loads(request.form["json"]) == {"io_5": {"action": "get", "ExtId": 1, "IOId": "5"}}


async def test_get_io_live_states_identical_pairs_collapse_across_int_and_string(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_5": "7"}})

    assert await logged_in.get_io_live_states([IoAddress(1, "5"), IoAddress("1", "5"), IoAddress(1, "5")]) == {"5": "7"}
    (request,) = comexio.received_at("POST", DASHBOARD_REFRESH_PATH)
    assert json.loads(request.form["json"]) == {"io_5": {"action": "get", "ExtId": 1, "IOId": "5"}}


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("21,5", "21.5"), (" -3,25 ", "-3.25"), ("+2", "+2"), ("0", "0"), (1.5, "1.5"), (1e-07, "0.0000001"), (3, "3")],
)
async def test_get_io_live_states_normalizes_the_decimal_comma(
    logged_in: ComexioClient, comexio: FakeComexio, answer: Any, expected: str
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": answer}})

    assert await logged_in.get_io_live_states([IoAddress(1, "1")]) == {"1": expected}


async def test_get_io_live_states_warns_once_about_unexpected_answers(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json(
        "POST",
        DASHBOARD_REFRESH_PATH,
        {"result": {"io_1": "Warning: undefined index", "io_2": "0:not_found", "io_3": "", "io_5": "4"}},
    )

    with caplog.at_level(logging.DEBUG, logger="aiocomexio.client"):
        states = await logged_in.get_io_live_states(
            [IoAddress(1, "1"), IoAddress(1, "2"), IoAddress(1, "3"), IoAddress(1, "4"), IoAddress(1, "5")]
        )

    assert states == {"5": "4"}
    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    message = warning.getMessage()
    # The whole message is pinned: no answer content (it could wrap an IO reading, it stays at DEBUG),
    # and neither the not_found sentinel (IO 2) nor the absent answer (IO 4).
    assert message == (
        "Dropped 2 unexpected IO live answers from dashboard/refresh (IO id: answer type): '1': str; '3': str"
    )
    assert "undefined index" in caplog.text


async def test_get_io_live_states_explicit_null_warns_but_absent_key_does_not(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": None, "io_2": "5"}})

    with caplog.at_level(logging.DEBUG, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1"), IoAddress(1, "2"), IoAddress(1, "3")]) == {
            "2": "5"
        }

    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    message = warning.getMessage()
    assert "Dropped 1 unexpected IO live answers" in message
    assert "'1': NoneType" in message
    assert "'3'" not in message


async def test_get_io_live_states_only_null_answers_is_not_reported_as_none_answered(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": None}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1")]) == {}

    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert "Dropped 1 unexpected IO live answers" in messages[0]


async def test_get_io_live_states_keeps_raw_line_breaks_out_of_the_logs(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_a\nforged": "oops\nline", "io_b\rx": None}})

    with caplog.at_level(logging.DEBUG, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "a\nforged"), IoAddress(1, "b\rx")]) == {}

    assert caplog.records
    for record in caplog.records:
        assert "\n" not in record.getMessage()
        assert "\r" not in record.getMessage()
    assert r"'a\nforged'" in caplog.text


async def test_get_io_live_states_not_found_and_absent_answers_do_not_warn(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": "0:not_found", "io_2": " 7:not_found\n"}})

    with caplog.at_level(logging.DEBUG, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1"), IoAddress(1, "2"), IoAddress(1, "3")]) == {}

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert "No live value for IO '1'" in caplog.text


@pytest.mark.parametrize("payload", [{"result": []}, {"error": "x"}, ["result"]])
async def test_get_io_live_states_without_result_object_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, payload)

    ios = [IoAddress(1, "1")]
    with pytest.raises(ComexioDataError, match="no result object"):
        await logged_in.get_io_live_states(ios)


async def test_get_io_live_states_non_json_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", DASHBOARD_REFRESH_PATH, "<html>error</html>")

    ios = [IoAddress(1, "1")]
    with pytest.raises(ComexioDataError, match="not JSON"):
        await logged_in.get_io_live_states(ios)


async def test_get_io_live_states_on_expired_session_raises_authentication_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("POST", DASHBOARD_REFRESH_PATH, "<html><form>Anmeldung</form></html>")

    ios = [IoAddress(1, "1")]
    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_io_live_states(ios)


async def test_get_io_live_states_warns_when_the_answer_holds_none_of_the_requested_ios(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"1": "5", "knxIo_11_3": "7"}})

    with caplog.at_level(logging.DEBUG, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1"), IoAddress(1, "2")]) == {}

    (warning,) = [r for r in caplog.records if r.levelno == logging.WARNING]
    # Only the answer's keys are logged, never its values (IO readings): the whole message is pinned.
    assert warning.getMessage() == (
        "dashboard/refresh answered none of the 2 requested IOs (format change or wrong ids?), "
        "keys: ['1', 'knxIo_11_3']"
    )


async def test_get_io_live_states_warns_when_the_result_is_empty(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1")]) == {}

    assert "none of the 1 requested IOs" in caplog.text


async def test_get_io_live_states_some_answered_does_not_warn_about_none_answered(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    # io_1 answered (even with the not_found sentinel), io_2 absent: some IOs answered, so no such warning.
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": "0:not_found"}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.get_io_live_states([IoAddress(1, "1"), IoAddress(1, "2")]) == {}

    assert not caplog.records


@pytest.mark.parametrize(("answer", "expected"), [(1e22, "10000000000000000000000"), (-1e-07, "-0.0000001")])
async def test_get_io_live_states_formats_float_answers_without_exponent(
    logged_in: ComexioClient, comexio: FakeComexio, answer: float, expected: str
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": answer}})

    assert await logged_in.get_io_live_states([IoAddress(1, "1")]) == {"1": expected}


async def test_get_io_live_states_accepts_a_zero_padded_ext_id_as_its_integer_value(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"io_5": "7"}})

    assert await logged_in.get_io_live_states([IoAddress(ext_id="007", io_id="5")]) == {"5": "7"}
    (request,) = comexio.received_at("POST", DASHBOARD_REFRESH_PATH)
    assert json.loads(request.form["json"]) == {"io_5": {"action": "get", "ExtId": 7, "IOId": "5"}}


@pytest.mark.parametrize(
    ("connection", "expected"),
    [
        (json.dumps({"7": [1, 0], "9": 5}), {"7": [1, 0], "9": [5]}),
        (json.dumps([[0], [1]]), {"0": [0], "1": [1]}),
        ({"7": [1]}, {"7": [1]}),
        ("0:not_found", {}),
        (json.dumps("text"), {}),  # any non-JSON-looking string is the "not running" sentinel
        ("", {}),
        (None, {}),
        ([], {}),
        ({}, {}),
    ],
)
async def test_get_function_plan_connection_values(
    logged_in: ComexioClient, comexio: FakeComexio, connection: Any, expected: dict[str, list[Any]]
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"connection": connection}})

    assert await logged_in.get_function_plan_connection_values(3) == expected


@pytest.mark.parametrize("connection", ["{broken", "[1,", 5, True, 0, False])
async def test_get_function_plan_connection_values_malformed_raises(
    logged_in: ComexioClient, comexio: FakeComexio, connection: Any
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"connection": connection}})

    with pytest.raises(ComexioDataError):
        await logged_in.get_function_plan_connection_values(3)


@pytest.mark.parametrize("payload", [{"result": {}}, {"result": []}, {"error": "x"}, ["result"]])
async def test_get_function_plan_connection_values_without_connection_entry_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, payload)

    with pytest.raises(ComexioDataError, match=r"result\.connection"):
        await logged_in.get_function_plan_connection_values(3)


async def test_get_function_plan_connection_values_http_error_raises(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {}, status=502)

    with pytest.raises(ComexioResponseError):
        await logged_in.get_function_plan_connection_values(3)


async def test_get_function_plan_run_states(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    """Answers as observed live: running plans send JSON (also "{}"), stopped ones "0:not_found"."""
    comexio.serve_json(
        "POST",
        DASHBOARD_REFRESH_PATH,
        {
            "result": {
                "fup_1": json.dumps({"408": [1]}),
                "fup_2": "{}",
                "fup_3": "0:not_found",
                "fup_4": {"7": [0]},
                "fup_5": "[]",
                "fup_6": " 12:not_found ",
            }
        },
    )

    states = await logged_in.get_function_plan_run_states([1, 2, 3, 4, 5, 6, 3])

    assert states == {1: True, 2: True, 3: False, 4: True, 5: True, 6: False}
    (request,) = comexio.received_at("POST", DASHBOARD_REFRESH_PATH)
    assert json.loads(request.form["json"]) == {
        f"fup_{fub_id}": {"action": "fupValueData", "fupId": fub_id} for fub_id in (1, 2, 3, 4, 5, 6)
    }


@pytest.mark.parametrize(
    "answer",
    [None, "", "  ", 0, False, 5, "Warning: x", "<br />", "1:busy", "null", "0", "{broken", "not_found"],
)
async def test_get_function_plan_run_states_leaves_out_unknown_answers(
    logged_in: ComexioClient, comexio: FakeComexio, answer: Any
) -> None:
    """Neither JSON nor the sentinel: a caller must keep its last known state, not read "stopped"."""
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, {"result": {"fup_1": answer, "fup_2": "{}"}})

    assert await logged_in.get_function_plan_run_states([1, 2, 3]) == {2: True}


async def test_get_function_plan_run_states_without_ids_sends_nothing(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    assert await logged_in.get_function_plan_run_states([]) == {}
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


@pytest.mark.parametrize("fub_ids", [["1"], [1.0], [True]])
async def test_get_function_plan_run_states_rejects_non_int_ids(
    logged_in: ComexioClient, comexio: FakeComexio, fub_ids: list[Any]
) -> None:
    with pytest.raises(TypeError, match="fub_ids"):
        await logged_in.get_function_plan_run_states(fub_ids)
    assert comexio.received_at("POST", DASHBOARD_REFRESH_PATH) == []


@pytest.mark.parametrize("payload", [{"result": []}, {"error": "x"}, ["result"]])
async def test_get_function_plan_run_states_without_result_object_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", DASHBOARD_REFRESH_PATH, payload)

    with pytest.raises(ComexioDataError, match="no result object"):
        await logged_in.get_function_plan_run_states([1])


async def test_get_function_plan_run_states_on_expired_session_raises_authentication_error(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_text("POST", DASHBOARD_REFRESH_PATH, "<html><form>Anmeldung</form></html>")

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_function_plan_run_states([1])


# --- function plans ------------------------------------------------------------------------


async def test_load_function_plan_rekeys_list_collections(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    fub_ids: list[str] = []

    async def load(request: web.Request) -> web.Response:
        fub_ids.append(request.query["fubid"])
        return json_response({"elements": [_ELEMENT], "connections": [_CONNECTION], "extra": 1})

    comexio.serve("GET", LOAD_ELEMENTS_PATH, load)

    plan = await logged_in.load_function_plan(4)

    assert fub_ids == ["4"]
    assert plan == {"elements": {"7": _ELEMENT}, "connections": {"0": _CONNECTION}, "extra": 1}


async def test_load_function_plan_null_collections_are_empty(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("GET", LOAD_ELEMENTS_PATH, {"elements": None})

    assert await logged_in.load_function_plan(4) == {"elements": {}, "connections": {}}


async def test_load_function_plan_strict_accepts_empty_collections(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_json("GET", LOAD_ELEMENTS_PATH, {"elements": [], "connections": []})

    assert await logged_in.load_function_plan(4, strict=True) == {"elements": {}, "connections": {}}


@pytest.mark.parametrize(
    ("payload", "strict"),
    [
        ({"elements": None}, True),
        ({"error": "no plan"}, True),
        ({"elements": {}}, True),
        ({"elements": {}, "connections": None}, True),
        (["x"], False),
        ({"elements": [1]}, False),
        ({"elements": 5}, False),
    ],
)
async def test_load_function_plan_rejects_unusable_payload(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any, strict: bool
) -> None:
    comexio.serve_json("GET", LOAD_ELEMENTS_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.load_function_plan(4, strict=strict)


async def test_load_all_function_plans_filters_and_skips_malformed(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json(
        "GET",
        LOAD_ALL_ELEMENTS_PATH,
        {
            "1": {"elements": {"7": _ELEMENT}, "connections": []},
            "2": {"elements": {}, "connections": {}},
            "3": {"error": "x"},
            "4": "not an object",
            "5": {"elements": ["not an object"]},
            "x": {"elements": {}},
        },
    )

    with caplog.at_level(logging.DEBUG, logger="aiocomexio.client"):
        plans = await logged_in.load_all_function_plans([1, 3, 4, 5, 9])
    strict = await logged_in.load_all_function_plans(strict=True)

    assert plans == {
        1: {"elements": {"7": _ELEMENT}, "connections": {}},
        3: {"error": "x", "elements": {}, "connections": {}},
    }
    assert "plan 4" in caplog.text
    assert "plan 5" in caplog.text
    assert "missing from the bulk result: [4, 5, 9]" in caplog.text
    assert sorted(strict) == [1, 2]


async def test_load_all_function_plans_caps_a_long_non_numeric_key_in_the_warning(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    key = "x" * 1000
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, {"1": {"elements": {}, "connections": {}}, key: {}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert sorted(await logged_in.load_all_function_plans()) == [1]

    (warning,) = caplog.records
    assert warning.getMessage() == f"Skipping bulk function plan entry with non-numeric id {repr(key)[:200]}..."


async def test_load_all_function_plans_strict_requires_the_connections_collection(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json(
        "GET",
        LOAD_ALL_ELEMENTS_PATH,
        {
            "1": {"elements": {"7": _ELEMENT}},
            "2": {"elements": [], "scenes": [], "connections": []},
            "3": {"elements": {}, "connections": None},
        },
    )

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        strict = await logged_in.load_all_function_plans(strict=True)
    lenient = await logged_in.load_all_function_plans()

    assert strict == {2: {"elements": {}, "scenes": [], "connections": {}}}
    assert "Skipping bulk function plan 1: payload has no connections collection" in caplog.text
    assert "Skipping bulk function plan 3: payload has no connections collection" in caplog.text
    assert sorted(lenient) == [1, 2, 3]


@pytest.mark.parametrize(
    "payload",
    [{"connections": {}}, {"elements": 5, "connections": {}}],
    ids=["elements-missing", "elements-wrong-type"],
)
async def test_load_all_function_plans_strict_skips_a_plan_without_a_real_elements_collection(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture, payload: dict[str, Any]
) -> None:
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, {"1": payload, "2": {"elements": {}, "connections": {}}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        strict = await logged_in.load_all_function_plans(strict=True)

    assert sorted(strict) == [2]
    assert "Skipping bulk function plan 1: payload has no elements collection" in caplog.text
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


async def test_load_all_function_plans_strict_warning_names_both_missing_collections(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, {"1": {"scenes": []}})

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.load_all_function_plans(strict=True) == {}

    assert "Skipping bulk function plan 1: payload has no elements and no connections collection" in (caplog.text)


_STRICT_PARITY_CASES = [
    ({"elements": {}, "connections": {}}, True),
    ({"elements": [], "scenes": [], "connections": []}, True),
    ({"elements": {"7": _ELEMENT}, "connections": []}, True),
    ({"elements": {}}, False),
    ({"connections": {}}, False),
    ({"elements": {}, "connections": None}, False),
    ({"elements": {}, "connections": 5}, False),
    ({"elements": {}, "connections": "x"}, False),
    ({"elements": 5, "connections": {}}, False),
    ({"elements": [1], "connections": {}}, False),
    ({"error": "no plan"}, False),
    ({}, False),
    (["x"], False),
    ("x", False),
    (None, False),
]


@pytest.mark.parametrize(
    ("payload", "accepted"), _STRICT_PARITY_CASES, ids=[repr(p)[:40] for p, _ in _STRICT_PARITY_CASES]
)
async def test_strict_single_and_bulk_load_agree_on_accept_and_reject(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any, accepted: bool
) -> None:
    comexio.serve_json("GET", LOAD_ELEMENTS_PATH, payload)
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, {"4": payload})
    try:
        single: dict[str, Any] | None = await logged_in.load_function_plan(4, strict=True)
    except ComexioDataError:
        single = None

    bulk = await logged_in.load_all_function_plans(strict=True)

    assert (single is not None) is accepted
    assert (4 in bulk) is accepted
    if single is not None:
        assert bulk[4] == single


async def test_load_all_function_plans_with_empty_filter_skips_the_request(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    requests_before = len(comexio.requests)

    assert await logged_in.load_all_function_plans([]) == {}
    assert len(comexio.requests) == requests_before


async def test_load_all_function_plans_empty_array_is_no_plans(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, [])

    assert await logged_in.load_all_function_plans() == {}


@pytest.mark.parametrize("second", [{"elements": {"7": _ELEMENT}}, "not an object"])
async def test_load_all_function_plans_same_id_twice_raises(
    logged_in: ComexioClient, comexio: FakeComexio, second: Any
) -> None:
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, {"1": {"elements": {}}, "01": second})

    with pytest.raises(ComexioDataError, match="plan 1 twice"):
        await logged_in.load_all_function_plans()


async def test_load_all_function_plans_non_object_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("GET", LOAD_ALL_ELEMENTS_PATH, ["x"])

    with pytest.raises(ComexioDataError):
        await logged_in.load_all_function_plans()


# --- system info ---------------------------------------------------------------------------


async def test_get_bus_workload(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("POST", BUS_WORKLOAD_PATH, {"workload": 12, "sd": True})

    assert await logged_in.get_bus_workload() == {"workload": 12, "sd": True}


async def test_get_bus_workload_non_object_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("POST", BUS_WORKLOAD_PATH, [12])

    with pytest.raises(ComexioDataError):
        await logged_in.get_bus_workload()


_SYSTEM_DASHBOARD_PATH = "/admin/admin_dashboard/home/"
_RUN_DURATION_PATH = "/admin/admin_dashboard/run_duration"


async def test_get_system_info(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _SYSTEM_DASHBOARD_PATH, load_fixture("system_dashboard_page.html"))

    assert await logged_in.get_system_info() == SystemInfo(
        free_storage_percent=43.0,
        time_server=TimeServerSettings(enabled=True, server="ntp.example.org", update_interval=86400),
    )

    # The same URL with restart=1 reboots the system: the read must send no query at all.
    (request,) = comexio.received_at("GET", _SYSTEM_DASHBOARD_PATH)
    assert request.query == {}


async def test_get_system_info_without_any_information_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _SYSTEM_DASHBOARD_PATH, "<html><body>kein Inhalt</body></html>")

    with pytest.raises(ComexioDataError) as err:
        await logged_in.get_system_info()
    assert str(err.value) == "System dashboard page (37 chars) shows no system information"


_FREE_STORAGE_ONLY = (
    '<html><script>var $I18N = {"module": {"free_flash": "Freier Speicherplatz"}};</script>'
    "<table><tr><td>Freier Speicherplatz:</td><td>43%</td></tr></table></html>"
)
_TIME_SERVER_ONLY = (
    '<html><input type="checkbox" id="use_timeserver" /><input type="text" id="timeserver" value="" /></html>'
)


@pytest.mark.parametrize(
    ("page", "expected", "missing"),
    [
        (_FREE_STORAGE_ONLY, SystemInfo(free_storage_percent=43.0, time_server=None), "time_server"),
        (
            _TIME_SERVER_ONLY,
            SystemInfo(
                free_storage_percent=None,
                time_server=TimeServerSettings(enabled=False, server="", update_interval=None),
            ),
            "free_storage_percent",
        ),
    ],
)
async def test_get_system_info_reports_a_missing_part_as_none(
    logged_in: ComexioClient,
    comexio: FakeComexio,
    caplog: pytest.LogCaptureFixture,
    page: str,
    expected: SystemInfo,
    missing: str,
) -> None:
    comexio.serve_text("GET", _SYSTEM_DASHBOARD_PATH, page)

    with caplog.at_level(logging.WARNING, logger="aiocomexio.client"):
        assert await logged_in.get_system_info() == expected

    assert [record.getMessage() for record in caplog.records] == [
        f"System dashboard page of {logged_in.host!r} does not show {missing}"
    ]


async def test_get_system_info_login_form_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _SYSTEM_DASHBOARD_PATH, LOGIN_PAGE)

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_system_info()


async def test_get_uptime(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("POST", _RUN_DURATION_PATH, {"duration": "12 Tage 21:16:16"})

    assert await logged_in.get_uptime() == timedelta(days=12, hours=21, minutes=16, seconds=16)

    (request,) = comexio.received_at("POST", _RUN_DURATION_PATH)
    assert request.form == {}
    assert request.xhr
    assert urlsplit(request.referer or "").path == _SYSTEM_DASHBOARD_PATH


async def test_get_uptime_non_json_answer_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", _RUN_DURATION_PATH, "kein JSON")

    with pytest.raises(ComexioDataError) as err:
        await logged_in.get_uptime()
    assert str(err.value) == "Uptime answer is not JSON: 'kein JSON'"


@pytest.mark.parametrize(
    "payload",
    [{"duration": "bald"}, {"duration": 12}, {"time": "12 Tage 21:16:16"}, ["12 Tage 21:16:16"], None],
)
async def test_get_uptime_without_parseable_duration_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", _RUN_DURATION_PATH, payload)

    with pytest.raises(ComexioDataError) as err:
        await logged_in.get_uptime()
    assert str(err.value) == f"Uptime answer carries no parseable duration: {payload!r}"


@pytest.mark.parametrize(
    "page",
    # The English login form carries no "Anmeldung": the submit button gives it away in any language.
    [LOGIN_PAGE, LOGIN_PAGE.replace("Anmeldung", "Login").replace("Anmelden", "Log in")],
)
async def test_get_uptime_login_form_raises(logged_in: ComexioClient, comexio: FakeComexio, page: str) -> None:
    comexio.serve_text("POST", _RUN_DURATION_PATH, page)

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_uptime()


_OS_UPDATE_PATH = "/admin/admin_dashboard/check_for_update/"
_OS_UPDATE_ANSWER = {
    "ok": True,
    "firmware": "version=11.1.6",
    "firmware_date": "time=2026.12.15-12:09:17",
    "beta_firmware": "version=11.1 beta=1",
    "beta_firmware_date": "time=2026.05.12-04:55:47",
}


async def test_check_os_update(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("GET", _OS_UPDATE_PATH, _OS_UPDATE_ANSWER)

    assert await logged_in.check_os_update() == OsUpdate(release_version="11.1.6")

    (request,) = comexio.received_at("GET", _OS_UPDATE_PATH)
    assert request.query == {}
    assert request.xhr
    assert urlsplit(request.referer or "").path == _SYSTEM_DASHBOARD_PATH


async def test_check_os_update_non_json_answer_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _OS_UPDATE_PATH, "kein JSON")

    with pytest.raises(ComexioDataError) as err:
        await logged_in.check_os_update()
    assert str(err.value) == "OS update answer is not JSON: 'kein JSON'"


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": False, "firmware": "version=11.1.6"},
        {"ok": True},
        {"ok": True, "firmware": "version=beta"},
        ["version=11.1.6"],
        None,
    ],
)
async def test_check_os_update_without_a_release_version_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("GET", _OS_UPDATE_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.check_os_update()


async def test_check_os_update_login_form_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _OS_UPDATE_PATH, LOGIN_PAGE)

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.check_os_update()


_OS_UPDATE_START_PATH = "/admin/admin_dashboard/init_auto_update/"
_OS_UPDATE_STATUS_PATH = "/admin/admin_dashboard/get_auto_update_status/"
_SERVER_VERSION_PATH = "/admin/admin_dashboard/serverversion/"


@pytest.mark.parametrize(("connected", "expected"), [(False, "false"), (True, "true")])
async def test_start_os_update(logged_in: ComexioClient, comexio: FakeComexio, connected: bool, expected: str) -> None:
    comexio.serve_json("POST", _OS_UPDATE_START_PATH, {"ok": True})

    await logged_in.start_os_update(connected=connected)

    (request,) = comexio.received_at("POST", _OS_UPDATE_START_PATH)
    assert request.form == {"beta": "standard", "connected": expected}
    assert request.xhr
    assert urlsplit(request.referer or "").path == _SYSTEM_DASHBOARD_PATH


async def test_start_os_update_leaves_the_extensions_alone_by_default(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    comexio.serve_json("POST", _OS_UPDATE_START_PATH, {"ok": True})

    await logged_in.start_os_update()

    (request,) = comexio.received_at("POST", _OS_UPDATE_START_PATH)
    assert request.form["connected"] == "false"


async def test_start_os_update_refused_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("POST", _OS_UPDATE_START_PATH, {"ok": False})

    with pytest.raises(ComexioRequestRejectedError):
        await logged_in.start_os_update()


@pytest.mark.parametrize("payload", [{}, {"ok": "true"}, {"ok": 0}, {"ok": 1}, {"ok": None}, ["ok"], None])
async def test_start_os_update_unclear_answer_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", _OS_UPDATE_START_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.start_os_update()


async def test_start_os_update_non_json_answer_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", _OS_UPDATE_START_PATH, "kein JSON")

    with pytest.raises(ComexioDataError) as err:
        await logged_in.start_os_update()
    assert str(err.value) == "OS update start answer is not JSON: 'kein JSON'"


async def test_start_os_update_login_form_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", _OS_UPDATE_START_PATH, LOGIN_PAGE)

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.start_os_update()


async def test_start_os_update_is_never_sent_twice_after_a_dropped_connection(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    # A start Comexio took but did not answer must not be repeated: Comexio would start the installation twice.
    async def drop(request: web.Request) -> web.StreamResponse:
        assert request.transport is not None
        request.transport.close()
        return web.Response()

    comexio.serve("POST", _OS_UPDATE_START_PATH, drop)

    with pytest.raises(ComexioConnectionError):
        await logged_in.start_os_update()
    assert len(comexio.received_at("POST", _OS_UPDATE_START_PATH)) == 1


async def test_get_os_update_status(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("POST", _OS_UPDATE_STATUS_PATH, {"running": True, "info": "Download\nInstall"})

    assert await logged_in.get_os_update_status() == OsUpdateStatus(running=True, info="Download Install")

    (request,) = comexio.received_at("POST", _OS_UPDATE_STATUS_PATH)
    assert set(request.form) == {"rnd"}
    assert request.form["rnd"].isdigit()
    assert request.xhr
    assert urlsplit(request.referer or "").path == _SYSTEM_DASHBOARD_PATH


@pytest.mark.parametrize("payload", [{"info": "x"}, {"running": "yes"}, {"running": 1}, [], None])
async def test_get_os_update_status_without_a_running_flag_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", _OS_UPDATE_STATUS_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.get_os_update_status()


async def test_get_os_update_status_non_json_answer_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", _OS_UPDATE_STATUS_PATH, "kein JSON")

    with pytest.raises(ComexioDataError) as err:
        await logged_in.get_os_update_status()
    assert str(err.value) == "OS update status is not JSON: 'kein JSON'"


async def test_get_os_update_status_login_form_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", _OS_UPDATE_STATUS_PATH, LOGIN_PAGE)

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_os_update_status()


async def test_get_os_update_status_dropped_connection_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    # Comexio restarting mid-update must not read as "running: False".
    async def drop(request: web.Request) -> web.StreamResponse:
        assert request.transport is not None
        request.transport.close()
        return web.Response()

    comexio.serve("POST", _OS_UPDATE_STATUS_PATH, drop)

    with pytest.raises(ComexioConnectionError):
        await logged_in.get_os_update_status()


async def test_get_server_version(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("GET", _SERVER_VERSION_PATH, {"version": " 11.1.6 "})

    assert await logged_in.get_server_version() == "11.1.6"

    (request,) = comexio.received_at("GET", _SERVER_VERSION_PATH)
    assert request.xhr
    assert urlsplit(request.referer or "").path == _SYSTEM_DASHBOARD_PATH


@pytest.mark.parametrize("payload", [{}, {"version": ""}, {"version": "  "}, {"version": 11}, ["11.1.6"], None])
async def test_get_server_version_without_a_version_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("GET", _SERVER_VERSION_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.get_server_version()


async def test_get_server_version_non_json_answer_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _SERVER_VERSION_PATH, "kein JSON")

    with pytest.raises(ComexioDataError) as err:
        await logged_in.get_server_version()
    assert str(err.value) == "Server version answer is not JSON: 'kein JSON'"


async def test_get_server_version_login_form_raises(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("GET", _SERVER_VERSION_PATH, LOGIN_PAGE)

    with pytest.raises(ComexioAuthenticationError):
        await logged_in.get_server_version()


async def test_is_logged_in(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_json("POST", BUS_WORKLOAD_PATH, {"workload": 12})

    assert await logged_in.is_logged_in() is True


async def test_is_logged_in_false_on_the_login_page(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", BUS_WORKLOAD_PATH, LOGIN_PAGE)

    assert await logged_in.is_logged_in() is False


@pytest.mark.parametrize("body", ["<html><nav>Anmeldung</nav>Fehler</html>", "null", "[12]"])
async def test_is_logged_in_other_answer_is_a_data_error(
    logged_in: ComexioClient, comexio: FakeComexio, body: str
) -> None:
    # Only the login form means "logged out" — an error page that mentions "Anmeldung" does not.
    comexio.serve_text("POST", BUS_WORKLOAD_PATH, body)

    with pytest.raises(ComexioDataError):
        await logged_in.is_logged_in()


async def test_is_logged_in_asks_once_more_after_a_dropped_connection(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    # A pooled keep-alive connection Comexio already closed must not read as "logged out" or an error.
    calls = 0

    async def drop_first(request: web.Request) -> web.StreamResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert request.transport is not None
            request.transport.close()
        return web.json_response({"workload": 12})

    comexio.serve("POST", BUS_WORKLOAD_PATH, drop_first)

    assert await logged_in.is_logged_in() is True
    assert calls == 2


async def test_is_logged_in_raises_when_the_connection_drops_twice(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    async def drop(request: web.Request) -> web.StreamResponse:
        assert request.transport is not None
        request.transport.close()
        return web.Response()

    comexio.serve("POST", BUS_WORKLOAD_PATH, drop)

    with pytest.raises(ComexioConnectionError):
        await logged_in.is_logged_in()
    assert len(comexio.received_at("POST", BUS_WORKLOAD_PATH)) == 2


async def test_is_logged_in_does_not_retry_other_failures(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve_text("POST", BUS_WORKLOAD_PATH, "", status=500)

    with pytest.raises(ComexioResponseError):
        await logged_in.is_logged_in()
    assert len(comexio.received_at("POST", BUS_WORKLOAD_PATH)) == 1


async def test_is_logged_in_does_not_retry_other_connection_errors(
    logged_in: ComexioClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def refuse(*_args: Any, **_kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        raise ComexioConnectionError("Session check failed") from aiohttp.ClientConnectionError("refused")

    monkeypatch.setattr(logged_in, "_request_text", refuse)

    with pytest.raises(ComexioConnectionError):
        await logged_in.is_logged_in()
    assert calls == 1


async def test_check_extension_firmware(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    updates = [{"name": "BASE", "update": False}]
    comexio.serve_json("POST", EXTENSION_FIRMWARE_PATH, {"ok": "ok", "data": updates})

    assert await logged_in.check_extension_firmware() == updates


@pytest.mark.parametrize(
    "payload",
    [{"ok": "error", "msg": "busy"}, {"ok": "ok", "data": {}}, {"ok": "ok"}, {"ok": "ok", "data": [1]}, []],
)
async def test_check_extension_firmware_error_payload_raises(
    logged_in: ComexioClient, comexio: FakeComexio, payload: Any
) -> None:
    comexio.serve_json("POST", EXTENSION_FIRMWARE_PATH, payload)

    with pytest.raises(ComexioDataError):
        await logged_in.check_extension_firmware()


def test_host_property(client: ComexioClient, comexio: FakeComexio) -> None:
    assert client.host == comexio.host


# --- redirects of an unpinned client --------------------------------------------------------

_FROM_PATH = "/admin/from"
_TO_PATH = "/admin/to"


def _redirect_to(location: str) -> Any:
    async def redirect(_request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": location})

    return redirect


@pytest.mark.parametrize("location", [_TO_PATH, "http://{host}/admin/to", "HTTP://{host}/admin/to"])
async def test_unpinned_client_follows_a_redirect_on_the_same_host(
    client: ComexioClient, comexio: FakeComexio, location: str
) -> None:
    comexio.serve("GET", _FROM_PATH, _redirect_to(location.format(host=comexio.host)))
    comexio.serve_text("GET", _TO_PATH, "moved")

    assert await client._request_text("GET", _FROM_PATH, what="Moved") == "moved"
    assert comexio.requests == [("GET", _FROM_PATH), ("GET", _TO_PATH)]


@pytest.mark.parametrize("location", ["https://127.0.0.1/admin/to", "HTTPS://127.0.0.1:443/admin/to"])
async def test_unpinned_client_follows_a_redirect_on_to_https_of_the_same_host(
    client: ComexioClient, comexio: FakeComexio, location: str
) -> None:
    # Nothing serves HTTPS on 127.0.0.1:443 here: the connection error shows the redirect was followed, not refused.
    comexio.serve("GET", _FROM_PATH, _redirect_to(location))

    with pytest.raises(ComexioConnectionError):
        await client._request_text("GET", _FROM_PATH, what="Moved")


@pytest.mark.parametrize(
    "location",
    [
        "http://comexio.example.com/admin/to",  # another host
        "https://comexio.example.com/admin/to",  # HTTPS on its default port, but another host
        "//comexio.example.com/admin/to",  # scheme-relative, another host
        "http://localhost:{port}/admin/to",  # the same server under another host name
        "ftp://{host}/admin/to",  # not http(s)
        "http://127.0.0.1:1/admin/to",  # another port of the same host: maybe another service
        "https://127.0.0.1:8443/admin/to",  # HTTPS, but not on its default port
        "https://{host}/admin/to",  # HTTPS on the port of the plain HTTP server
    ],
)
async def test_unpinned_client_refuses_a_redirect_away_from_the_comexio_server(
    client: ComexioClient, comexio: FakeComexio, location: str
) -> None:
    location = location.format(host=comexio.host, port=urlsplit(f"http://{comexio.host}").port)
    comexio.serve("GET", _FROM_PATH, _redirect_to(location))
    request = client._request_text("GET", _FROM_PATH, what="Moved")

    with pytest.raises(ComexioResponseError) as excinfo:
        await request

    assert str(excinfo.value) == f"Moved refused: Comexio redirected to {location!r}, away from the Comexio server"
    assert comexio.requests == [("GET", _FROM_PATH)]


async def test_unpinned_client_refuses_an_unparsable_redirect(client: ComexioClient, comexio: FakeComexio) -> None:
    location = "http://127.0.0.1:99999/admin/to"
    comexio.serve("GET", _FROM_PATH, _redirect_to(location))
    request = client._request_text("GET", _FROM_PATH, what="Moved")

    with pytest.raises(ComexioResponseError) as excinfo:
        await request

    assert str(excinfo.value) == f"Moved failed: Comexio redirected to an unparsable location {location!r}"


@pytest.mark.parametrize(("status", "method", "followed_with"), [(302, "POST", "GET"), (307, "POST", "POST")])
async def test_unpinned_client_follows_a_redirect_like_aiohttp(
    client: ComexioClient, comexio: FakeComexio, status: int, method: str, followed_with: str
) -> None:
    async def moved(_request: web.Request) -> web.Response:
        return web.Response(status=status, headers={"Location": _TO_PATH})

    comexio.serve(method, _FROM_PATH, moved)
    comexio.serve_text(followed_with, _TO_PATH, "moved")

    body = await client._request_text(method, _FROM_PATH, what="Moved", data={"a": "1"}, params={"q": "1"})

    assert body == "moved"
    # A 302 turns the POST into a GET without the form, a 307 keeps both; the old query never follows.
    followed_form = {"a": "1"} if followed_with == "POST" else {}
    assert [(r.method, r.path, r.query, r.form) for r in comexio.received] == [
        (method, _FROM_PATH, {"q": "1"}, {"a": "1"}),
        (followed_with, _TO_PATH, {}, followed_form),
    ]


@pytest.mark.parametrize("status", [307, 308])
async def test_a_multipart_upload_is_not_sent_again_on_a_redirect_that_keeps_the_method(
    client: ComexioClient, comexio: FakeComexio, status: int
) -> None:
    async def moved(_request: web.Request) -> web.Response:
        return web.Response(status=status, headers={"Location": _TO_PATH})

    comexio.serve("POST", _FROM_PATH, moved)
    comexio.serve_text("POST", _TO_PATH, "moved")
    form = aiohttp.FormData()
    form.add_field("file", b"{}", filename="a.json", content_type="application/json")
    request = client._request_text("POST", _FROM_PATH, what="Uploading", data=form)

    with pytest.raises(ComexioResponseError) as excinfo:
        await request

    assert (
        str(excinfo.value)
        == f"Uploading failed: Comexio answered {status} to a multipart upload, which cannot be sent again"
    )
    assert excinfo.value.status == status
    assert comexio.requests == [("POST", _FROM_PATH)]


async def test_a_multipart_put_is_not_sent_again_on_a_302(client: ComexioClient, comexio: FakeComexio) -> None:
    # A 302 turns only a POST into a GET; a PUT keeps its method and so its body.
    async def moved(_request: web.Request) -> web.Response:
        return web.Response(status=302, headers={"Location": _TO_PATH})

    comexio.serve("PUT", _FROM_PATH, moved)
    form = aiohttp.FormData()
    form.add_field("file", b"{}", filename="a.json", content_type="application/json")
    request = client._request_text("PUT", _FROM_PATH, what="Uploading", data=form)

    with pytest.raises(ComexioResponseError) as excinfo:
        await request

    assert excinfo.value.status == 302
    assert comexio.requests == [("PUT", _FROM_PATH)]


@pytest.mark.parametrize("status", [302, 303])
async def test_a_multipart_upload_follows_a_redirect_that_turns_it_into_a_get(
    client: ComexioClient, comexio: FakeComexio, status: int
) -> None:
    async def moved(_request: web.Request) -> web.Response:
        return web.Response(status=status, headers={"Location": _TO_PATH})

    comexio.serve("POST", _FROM_PATH, moved)
    comexio.serve_text("GET", _TO_PATH, "moved")
    form = aiohttp.FormData()
    form.add_field("file", b"{}", filename="a.json", content_type="application/json")

    body = await client._request_text("POST", _FROM_PATH, what="Uploading", data=form)

    assert body == "moved"
    assert comexio.requests == [("POST", _FROM_PATH), ("GET", _TO_PATH)]


async def test_unpinned_client_stops_an_endless_redirect_loop(client: ComexioClient, comexio: FakeComexio) -> None:
    comexio.serve("GET", _FROM_PATH, _redirect_to(_FROM_PATH))
    request = client._request_text("GET", _FROM_PATH, what="Moved")

    with pytest.raises(ComexioResponseError) as excinfo:
        await request

    assert str(excinfo.value) == "Moved failed: more than 10 redirects"
    assert excinfo.value.status == 302
    assert comexio.requests == [("GET", _FROM_PATH)] * 11
