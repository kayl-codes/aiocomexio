"""ComexioClient.session_cookie / restore_session_cookie: keep a login across clients without logging in again.

The cookie is a credential: every test that handles one uses a made-up value and checks that it shows up nowhere.
"""

import asyncio
import logging
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from aiocomexio import (
    ComexioAuthenticationError,
    ComexioClient,
    ComexioError,
    IoAddress,
    LiveStates,
    session_kwargs,
)
from tests.common import load_fixture
from tests.fake_comexio import (
    BUS_WORKLOAD_PATH,
    DASHBOARD_REFRESH_PATH,
    FUNCTION_MODULE_PATH,
    LOGIN_PAGE,
    PASSWORD,
    SESSION_COOKIE,
    SESSION_VALUE,
    USERNAME,
    FakeComexio,
    Handler,
    json_response,
)

# A made-up session of an earlier run that Comexio no longer knows, and one that never was a login.
_STALE_VALUE = "SYNTHETIC-STALE-SESSION-0123456"
_SECRET_MARK = "SECRETMARK"  # a part no message about a value may repeat

_LOG_LEVEL = logging.DEBUG


@pytest.fixture
async def second_session() -> AsyncIterator[aiohttp.ClientSession]:
    """A session of its own, as a restarted integration has: an empty cookie jar."""
    async with aiohttp.ClientSession(**session_kwargs()) as session:
        yield session


@pytest.fixture
def second_client(comexio: FakeComexio, second_session: aiohttp.ClientSession) -> ComexioClient:
    """A client that has not logged in."""
    return ComexioClient(comexio.host, USERNAME, PASSWORD, session=second_session)


def _session_only(comexio: FakeComexio, method: str, path: str, payload: Any) -> list[str]:
    """Serve payload at path for the session cookie of a login only, else the login form; returns the Cookie headers."""
    seen: list[str] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(request.headers.get("Cookie", ""))
        if request.cookies.get(SESSION_COOKIE) != SESSION_VALUE:
            return web.Response(text=LOGIN_PAGE, content_type="text/html")
        return json_response(payload)

    comexio.serve(method, path, handler)
    return seen


# --- session_cookie ---------------------------------------------------------------------------------------------


async def test_session_cookie_is_none_without_a_login(client: ComexioClient) -> None:
    assert client.session_cookie() is None


async def test_session_cookie_after_a_login_is_the_one_comexio_set(logged_in: ComexioClient) -> None:
    assert logged_in.session_cookie() == SESSION_VALUE


async def test_session_cookie_ignores_cookies_of_other_hosts_and_other_names(
    client: ComexioClient, session: aiohttp.ClientSession
) -> None:
    session.cookie_jar.update_cookies({SESSION_COOKIE: _STALE_VALUE}, URL("http://192.0.2.1/"))
    session.cookie_jar.update_cookies({"other_cookie": _STALE_VALUE}, URL(f"http://{client.host}/"))

    assert client.session_cookie() is None


async def test_session_cookie_is_none_for_a_value_that_could_not_be_restored(
    client: ComexioClient, session: aiohttp.ClientSession
) -> None:
    session.cookie_jar.update_cookies({SESSION_COOKIE: "a/b"}, URL(f"http://{client.host}/"))

    assert client.session_cookie() is None


async def test_session_cookie_is_none_for_a_value_over_the_cap_and_the_cap_itself_is_exported(
    client: ComexioClient, session: aiohttp.ClientSession
) -> None:
    session.cookie_jar.update_cookies({SESSION_COOKIE: "x" * 128}, URL(f"http://{client.host}/"))
    assert client.session_cookie() == "x" * 128

    session.cookie_jar.update_cookies({SESSION_COOKIE: "x" * 129}, URL(f"http://{client.host}/"))
    assert client.session_cookie() is None


async def test_the_debug_line_about_an_unrestorable_cookie_does_not_name_it(
    client: ComexioClient, session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(_LOG_LEVEL)
    session.cookie_jar.update_cookies({SESSION_COOKIE: f"{_SECRET_MARK}/x"}, URL(f"http://{client.host}/"))

    assert client.session_cookie() is None

    assert "would refuse" in caplog.text  # the line was written
    assert _SECRET_MARK not in caplog.text


# --- restore_session_cookie -------------------------------------------------------------------------------------


async def test_a_restored_cookie_goes_out_with_the_first_request_of_a_new_client(
    logged_in: ComexioClient, second_client: ComexioClient, comexio: FakeComexio
) -> None:
    seen = _session_only(comexio, "POST", BUS_WORKLOAD_PATH, {"workload": 12})
    exported = logged_in.session_cookie()
    assert exported is not None

    await second_client.restore_session_cookie(exported)
    assert await second_client.is_logged_in() is True

    assert len(comexio.logins) == 1  # the new client never logged in
    (cookie_header,) = seen
    assert f"{SESSION_COOKIE}={SESSION_VALUE}" in cookie_header
    assert "comexio-client-time=" in cookie_header
    assert second_client.session_cookie() == SESSION_VALUE


async def test_a_restored_cookie_reads_live_states_without_a_login(
    logged_in: ComexioClient, second_client: ComexioClient, comexio: FakeComexio
) -> None:
    _session_only(comexio, "POST", DASHBOARD_REFRESH_PATH, {"result": {"1": "7"}})
    exported = logged_in.session_cookie()
    assert exported is not None

    await second_client.restore_session_cookie(exported)

    assert await second_client.get_live_states(1) == LiveStates(markers={"1": "7"}, knx={})
    assert len(comexio.logins) == 1


async def test_a_restored_cookie_comexio_no_longer_knows_is_not_logged_in(
    second_client: ComexioClient, comexio: FakeComexio
) -> None:
    _session_only(comexio, "POST", BUS_WORKLOAD_PATH, {"workload": 12})

    await second_client.restore_session_cookie(_STALE_VALUE)

    assert await second_client.is_logged_in() is False


async def test_a_client_without_a_cookie_is_not_logged_in(second_client: ComexioClient, comexio: FakeComexio) -> None:
    _session_only(comexio, "POST", BUS_WORKLOAD_PATH, {"workload": 12})

    assert await second_client.is_logged_in() is False


async def test_login_after_a_restore_clears_the_jar_and_logs_in_as_before(
    second_client: ComexioClient, comexio: FakeComexio
) -> None:
    await second_client.restore_session_cookie(_STALE_VALUE)
    assert second_client.session_cookie() == _STALE_VALUE

    await second_client.login()

    assert len(comexio.logins) == 1
    assert second_client.session_cookie() == SESSION_VALUE  # the login's cookie, not the restored one


async def test_a_restore_replaces_the_session_cookie_of_an_earlier_login(
    logged_in: ComexioClient, comexio: FakeComexio
) -> None:
    _session_only(comexio, "POST", BUS_WORKLOAD_PATH, {"workload": 12})

    await logged_in.restore_session_cookie(_STALE_VALUE)

    assert logged_in.session_cookie() == _STALE_VALUE
    assert await logged_in.is_logged_in() is False


async def test_a_restored_cookie_belongs_to_the_host_of_the_client_only(
    second_client: ComexioClient, second_session: aiohttp.ClientSession
) -> None:
    await second_client.restore_session_cookie(SESSION_VALUE)

    own = second_session.cookie_jar.filter_cookies(URL(f"http://{second_client.host}/admin/"))
    other = second_session.cookie_jar.filter_cookies(URL("http://192.0.2.1/admin/"))
    assert SESSION_COOKIE in own
    assert SESSION_COOKIE not in other


async def test_a_jar_that_drops_the_cookie_is_reported(comexio: FakeComexio) -> None:
    # aiohttp's default jar drops the cookies of a bare IP address: a session made without session_kwargs().
    async with aiohttp.ClientSession() as session:
        client = ComexioClient(comexio.host, USERNAME, PASSWORD, session=session)

        with pytest.raises(RuntimeError, match=r"session_kwargs\(\)") as err:
            await client.restore_session_cookie(SESSION_VALUE)
        assert SESSION_VALUE not in str(err.value)
        assert client.session_cookie() is None
        # The gate is free again: a second restore gets to the same answer instead of waiting for a lock.
        second_restore = asyncio.wait_for(client.restore_session_cookie(SESSION_VALUE), 5)
        with pytest.raises(RuntimeError):
            await second_restore


@pytest.mark.parametrize(
    ("host", "fingerprint"),
    [("127.0.0.1:8080", None), ("[::1]:8443", None), ("comexio.invalid", None), ("127.0.0.1:8443", "aa" * 32)],
    ids=["ipv4", "ipv6", "name", "pinned-https"],
)
async def test_the_round_trip_works_for_every_kind_of_host(
    second_session: aiohttp.ClientSession, host: str, fingerprint: str | None
) -> None:
    client = ComexioClient(host, USERNAME, PASSWORD, session=second_session, fingerprint=fingerprint)

    await client.restore_session_cookie(SESSION_VALUE)

    assert client.session_cookie() == SESSION_VALUE
    other = second_session.cookie_jar.filter_cookies(URL("http://192.0.2.1/admin/"))
    assert SESSION_COOKIE not in other


# --- invalid values ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        f"{_SECRET_MARK} x",
        f"{_SECRET_MARK}\tx",
        f"{_SECRET_MARK}\nx",
        f"{_SECRET_MARK};x",
        f"{_SECRET_MARK},x",
        f"{_SECRET_MARK}=x",
        f'{_SECRET_MARK}"x',
        f"{_SECRET_MARK}\\x",
        f"{_SECRET_MARK}/x",
        f"{_SECRET_MARK}\x00x",
        f"{_SECRET_MARK}\x7fx",
        f"{_SECRET_MARK}ä",
        _SECRET_MARK + "x" * 200,
    ],
    ids=[
        "space",
        "tab",
        "newline",
        "semicolon",
        "comma",
        "equals",
        "quote",
        "backslash",
        "slash",
        "nul",
        "del",
        "non-ascii",
        "too-long",
    ],
)
async def test_an_invalid_value_is_refused_without_naming_it(second_client: ComexioClient, value: str) -> None:
    with pytest.raises(ValueError) as err:  # noqa: PT011 - the text is checked below, by what it must not hold
        await second_client.restore_session_cookie(value)

    assert _SECRET_MARK not in str(err.value)
    assert _SECRET_MARK not in "".join(traceback.format_exception(err.value))
    assert second_client.session_cookie() is None


@pytest.mark.parametrize("value", ["", " ", "\t"], ids=["empty", "space", "tab"])
async def test_an_empty_or_blank_value_is_refused(second_client: ComexioClient, value: str) -> None:
    with pytest.raises(ValueError):  # noqa: PT011
        await second_client.restore_session_cookie(value)

    assert second_client.session_cookie() is None


@pytest.mark.parametrize(
    "value", [None, 12345, b"SECRETMARKbytes", ["SECRETMARK"]], ids=["none", "int", "bytes", "list"]
)
async def test_a_value_that_is_no_str_is_refused_without_naming_it(second_client: ComexioClient, value: Any) -> None:
    with pytest.raises(TypeError) as err:
        await second_client.restore_session_cookie(value)

    assert _SECRET_MARK not in str(err.value)
    assert second_client.session_cookie() is None


async def test_an_invalid_value_leaves_the_restored_cookie_alone(second_client: ComexioClient) -> None:
    await second_client.restore_session_cookie(_STALE_VALUE)

    with pytest.raises(ValueError):  # noqa: PT011
        await second_client.restore_session_cookie("not valid;")

    assert second_client.session_cookie() == _STALE_VALUE


async def test_the_longest_value_is_accepted(second_client: ComexioClient) -> None:
    value = "x" * 128

    await second_client.restore_session_cookie(value)

    assert second_client.session_cookie() == value


async def test_a_value_one_character_over_the_cap_is_refused_with_the_cap_named(second_client: ComexioClient) -> None:
    with pytest.raises(ValueError, match="longer than 128 characters"):
        await second_client.restore_session_cookie("x" * 129)


async def test_a_restore_leaves_exactly_one_session_cookie_in_the_jar(
    second_client: ComexioClient, second_session: aiohttp.ClientSession
) -> None:
    # A cookie of the same name under another scope (here: for every host) must not stay behind next to it.
    second_session.cookie_jar.update_cookies({SESSION_COOKIE: _STALE_VALUE})
    await second_client.restore_session_cookie(SESSION_VALUE)

    assert [morsel.value for morsel in second_session.cookie_jar if morsel.key == SESSION_COOKIE] == [SESSION_VALUE]


async def test_every_character_the_session_cookie_may_hold_survives_the_round_trip(
    second_client: ComexioClient,
) -> None:
    value = "AZaz09!#$%&'*+.^_`|~:-"

    await second_client.restore_session_cookie(value)

    assert second_client.session_cookie() == value


# --- the login gate ---------------------------------------------------------------------------------------------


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


async def _settle() -> None:
    """Let the tasks that can run, run."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_restore_waits_for_a_running_login_and_comes_after_it(
    client: ComexioClient, comexio: FakeComexio
) -> None:
    held_login = _Held(comexio.routes[("POST", "/board/home/login/")])
    comexio.serve("POST", "/board/home/login/", held_login)
    login = asyncio.create_task(client.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)

    restore = asyncio.create_task(client.restore_session_cookie(_STALE_VALUE))
    await _settle()
    assert not restore.done()  # the jar is the login's until it ends
    assert client.session_cookie() is None

    held_login.release.set()
    await asyncio.wait_for(asyncio.gather(login, restore), 5)

    assert client.session_cookie() == _STALE_VALUE  # the restore ran last and the login's cookie did not undo it


async def test_a_request_made_while_a_restore_waits_goes_out_with_the_restored_cookie(
    client: ComexioClient, comexio: FakeComexio
) -> None:
    seen = _session_only(comexio, "POST", BUS_WORKLOAD_PATH, {"workload": 12})
    held_login = _Held(comexio.routes[("POST", "/board/home/login/")])
    comexio.serve("POST", "/board/home/login/", held_login)
    login = asyncio.create_task(client.login())
    await asyncio.wait_for(held_login.arrived.wait(), 5)
    restore = asyncio.create_task(client.restore_session_cookie(_STALE_VALUE))
    await _settle()

    check = asyncio.create_task(client.is_logged_in())  # started behind the login and the restore
    await _settle()
    assert seen == []  # not sent yet

    held_login.release.set()
    await asyncio.wait_for(asyncio.gather(login, restore), 5)
    assert await asyncio.wait_for(check, 5) is False  # Comexio does not know the restored value

    (cookie_header,) = seen
    assert f"{SESSION_COOKIE}={_STALE_VALUE}" in cookie_header


async def test_two_restores_in_a_row_leave_the_later_value_as_the_only_cookie(
    second_client: ComexioClient, second_session: aiohttp.ClientSession
) -> None:
    await asyncio.wait_for(
        asyncio.gather(
            second_client.restore_session_cookie(_STALE_VALUE), second_client.restore_session_cookie(SESSION_VALUE)
        ),
        5,
    )

    values = [morsel.value for morsel in second_session.cookie_jar if morsel.key == SESSION_COOKIE]
    assert values == [SESSION_VALUE]


async def test_a_login_after_a_restore_replaces_the_restored_cookie(
    second_client: ComexioClient, comexio: FakeComexio
) -> None:
    await asyncio.wait_for(
        asyncio.gather(second_client.restore_session_cookie(_STALE_VALUE), second_client.login()), 10
    )

    assert second_client.session_cookie() == SESSION_VALUE  # the restore came first, the login cleared its cookie
    assert len(comexio.logins) == 1


async def test_a_restore_waits_for_the_requests_in_flight(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    held_check = _Held(lambda _request: _answer(json_response({"workload": 12})))
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    check = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_check.arrived.wait(), 5)

    restore = asyncio.create_task(logged_in.restore_session_cookie(_STALE_VALUE))
    await _settle()
    assert not restore.done()
    assert logged_in.session_cookie() == SESSION_VALUE  # the request in flight keeps its session

    held_check.release.set()
    assert await asyncio.wait_for(check, 5) is True
    await asyncio.wait_for(restore, 5)

    assert logged_in.session_cookie() == _STALE_VALUE


async def _answer(response: web.Response) -> web.Response:
    return response


async def test_a_cancelled_restore_does_not_lock_the_session(logged_in: ComexioClient, comexio: FakeComexio) -> None:
    held_check = _Held(lambda _request: _answer(json_response({"workload": 12})))
    comexio.serve("POST", BUS_WORKLOAD_PATH, held_check)
    check = asyncio.create_task(logged_in.is_logged_in())
    await asyncio.wait_for(held_check.arrived.wait(), 5)
    restore = asyncio.create_task(logged_in.restore_session_cookie(_STALE_VALUE))
    await _settle()

    restore.cancel()
    held_check.release.set()
    assert await asyncio.wait_for(check, 5) is True
    with pytest.raises(asyncio.CancelledError):
        await restore

    assert logged_in.session_cookie() == SESSION_VALUE  # a cancelled restore changed nothing
    assert await asyncio.wait_for(logged_in.is_logged_in(), 5) is True  # and the gate is free again


# --- what a read says about an ended session --------------------------------------------------------------------

_Read = Callable[[ComexioClient], Awaitable[object]]


async def _raw_config(client: ComexioClient) -> object:
    return await client.get_raw_config()


async def _live_states(client: ComexioClient) -> object:
    return await client.get_live_states(1)


async def _io_live_states(client: ComexioClient) -> object:
    return await client.get_io_live_states([IoAddress("0", "1")])


async def _bus_workload(client: ComexioClient) -> object:
    return await client.get_bus_workload()


@pytest.mark.parametrize(
    ("read", "method", "path", "payload"),
    [
        (_live_states, "POST", DASHBOARD_REFRESH_PATH, {"result": {"1": "7"}}),
        (_io_live_states, "POST", DASHBOARD_REFRESH_PATH, {"result": {"io_1": "5"}}),
        (_bus_workload, "POST", BUS_WORKLOAD_PATH, {"workload": 12}),
    ],
    ids=["get_live_states", "get_io_live_states", "get_bus_workload"],
)
async def test_a_read_with_a_cookie_comexio_no_longer_knows_raises_authentication_error(
    second_client: ComexioClient, comexio: FakeComexio, read: _Read, method: str, path: str, payload: Any
) -> None:
    _session_only(comexio, method, path, payload)
    await second_client.restore_session_cookie(_STALE_VALUE)

    with pytest.raises(ComexioAuthenticationError) as err:
        await read(second_client)

    assert _STALE_VALUE not in str(err.value)
    assert _STALE_VALUE not in repr(err.value)
    assert _STALE_VALUE not in "".join(traceback.format_exception(err.value))


async def test_get_raw_config_with_a_cookie_comexio_no_longer_knows_raises_authentication_error(
    second_client: ComexioClient, comexio: FakeComexio
) -> None:
    async def function_module(request: web.Request) -> web.Response:
        page = (
            LOGIN_PAGE
            if request.cookies.get(SESSION_COOKIE) != SESSION_VALUE
            else load_fixture("function_module_page.html")
        )
        return web.Response(text=page, content_type="text/html")

    comexio.serve("GET", FUNCTION_MODULE_PATH, function_module)
    await second_client.restore_session_cookie(_STALE_VALUE)

    with pytest.raises(ComexioAuthenticationError):
        await _raw_config(second_client)


# --- the cookie stays secret ------------------------------------------------------------------------------------


async def test_the_cookie_is_in_no_log_line_error_or_repr(
    logged_in: ComexioClient,
    second_client: ComexioClient,
    comexio: FakeComexio,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _session_only(comexio, "POST", BUS_WORKLOAD_PATH, {"workload": 12})
    caplog.set_level(_LOG_LEVEL)
    texts: list[str] = []

    exported = logged_in.session_cookie()
    assert exported is not None
    await second_client.restore_session_cookie(exported)
    assert await second_client.is_logged_in() is True
    await second_client.restore_session_cookie(_STALE_VALUE)
    assert await second_client.is_logged_in() is False
    texts += [repr(logged_in), str(logged_in), repr(second_client), str(second_client)]
    for bad in (f"{_STALE_VALUE};", 5):
        with pytest.raises((TypeError, ValueError)) as err:
            await second_client.restore_session_cookie(bad)  # type: ignore[arg-type]
        texts += [str(err.value), repr(err.value), "".join(traceback.format_exception(err.value))]

    assert caplog.records  # the DEBUG lines of the requests were captured: the check below looks at something
    texts.append(caplog.text)
    for text in texts:
        assert SESSION_VALUE not in text
        assert _STALE_VALUE not in text


async def test_the_cookie_is_not_in_the_error_of_a_failed_request(
    logged_in: ComexioClient, comexio: FakeComexio, caplog: pytest.LogCaptureFixture
) -> None:
    # A session that raises for a status keeps the request, with its Cookie header, in aiohttp's error.
    async with aiohttp.ClientSession(**session_kwargs(), raise_for_status=True) as session:
        failing = ComexioClient(comexio.host, USERNAME, PASSWORD, session=session)
        comexio.serve("POST", BUS_WORKLOAD_PATH, lambda _request: _answer(web.Response(status=500)))
        caplog.set_level(_LOG_LEVEL)
        await failing.restore_session_cookie(SESSION_VALUE)

        with pytest.raises(ComexioError) as err:
            await failing.is_logged_in()

    chain: list[str] = []
    error: BaseException | None = err.value
    while error is not None:
        chain += [str(error), repr(error), "".join(traceback.format_exception(error))]
        error = error.__cause__ or error.__context__
    for text in [*chain, caplog.text]:
        assert SESSION_VALUE not in text
