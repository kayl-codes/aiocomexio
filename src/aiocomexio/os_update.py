"""The Comexio OS update: the version Comexio offers, and the release notes of the manufacturer's download page.

Comexio itself reports the offered version (``/admin/admin_dashboard/check_for_update/``, see
``ComexioClient.check_os_update``); the answer carries no release notes. They stand on the manufacturer's public
download page, one ``<h4>11.1.6:</h4><ul><li>...</li></ul>`` block per version, which ``fetch_release_notes`` reads
without the admin session (the caller's session, never the one that holds the Comexio login cookie).

Everything read from the page is untrusted text: ``parse_release_notes`` hands back plain text only (tags removed,
entities decoded, whitespace collapsed), shortened and counted, never markup.
"""

import re
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

import aiohttp

from .exceptions import ComexioConnectionError, ComexioDataError, ComexioRequestRejectedError

RELEASE_NOTES_URL = "https://www.comexio.com/firmware-download/"

# The page is about 0.5 MiB; the cap only keeps a wrong answer from filling memory.
MAX_RELEASE_NOTES_PAGE_BYTES = 2 * 1024 * 1024
_READ_CHUNK_BYTES = 64 * 1024
RELEASE_NOTES_TIMEOUT_SEC = 20.0
# Redirects the page may take before the fetch gives up: the fetch follows this many and refuses one more.
MAX_RELEASE_NOTES_REDIRECTS = 3
MAX_RELEASE_NOTE_ITEMS = 20
MAX_RELEASE_NOTE_CHARS = 200

_RELEASE_KEY = "firmware"
# Up to six digits a part: a longer run is no version, and int() refuses more than 4300 digits.
_VERSION_FIELD_RE = re.compile(r"(?<![\w])version=(\d{1,6}(?:\.\d{1,6}){1,3})(?![\d.])", re.ASCII)
_HEADING_RE = re.compile(r"<h4[\s>]", re.IGNORECASE)
_VERSION_RE = re.compile(r"\d{1,6}(?:\.\d{1,6}){1,3}", re.ASCII)
_WHITESPACE_RE = re.compile(r"\s+")
_ELLIPSIS = "..."
# The progress text of a running update is a few lines; the cap only keeps a wrong answer from filling memory.
MAX_OS_UPDATE_INFO_CHARS = 2000


@dataclass(frozen=True, slots=True)
class OsUpdate:
    """What Comexio offers as its next operating system version.

    release_version is the release channel's version as dotted numbers ("11.1.6"). The beta channel is left out
    on purpose: the answer names its version in another form, and an update check follows the release channel.
    """

    release_version: str


@dataclass(frozen=True, slots=True)
class OsUpdateStatus:
    """Progress of an OS update Comexio is installing (``get_auto_update_status``).

    running is False when Comexio is not installing: not started, finished, or possibly failed. So it does not
    prove success, only a changed version (get_server_version) does. info is Comexio's own progress text,
    shortened, possibly empty. While the update restarts Comexio the request fails instead.
    """

    running: bool
    info: str


def parse_os_update_started(payload: Any) -> None:
    """Check the answer of ``init_auto_update``: Comexio took the update job.

    Raises ComexioRequestRejectedError if Comexio refused it (``ok`` is false) and ComexioDataError for any other
    answer without ``ok`` true: then it is unknown whether the installation started.
    """
    ok = payload.get("ok") if isinstance(payload, dict) else None
    if ok is False:
        raise ComexioRequestRejectedError(f"Comexio did not start the OS update: {_excerpt(payload)}")
    if ok is not True:
        raise ComexioDataError(f"OS update start answer does not say whether it started: {_excerpt(payload)}")


def parse_os_update_status(payload: Any) -> OsUpdateStatus:
    """The progress of the update from the answer of ``get_auto_update_status``.

    Raises ComexioDataError if the answer is no object or ``running`` is no boolean.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("running"), bool):
        raise ComexioDataError(f"OS update status carries no running flag: {_excerpt(payload)}")
    info = payload.get("info")
    text = _WHITESPACE_RE.sub(" ", info).strip() if isinstance(info, str) else ""
    if len(text) > MAX_OS_UPDATE_INFO_CHARS:
        text = text[: MAX_OS_UPDATE_INFO_CHARS - len(_ELLIPSIS)] + _ELLIPSIS
    return OsUpdateStatus(running=payload["running"], info=text)


def parse_os_update(payload: Any) -> OsUpdate:
    """The offered release version from the answer of check_for_update.

    Raises ComexioDataError if the answer is no object, reports no success or carries no release version
    ("version=11.1.6").
    """
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        raise ComexioDataError(f"OS update check returned an error payload: {_excerpt(payload)}")
    field = payload.get(_RELEASE_KEY)
    match = _VERSION_FIELD_RE.search(field) if isinstance(field, str) else None
    if match is None:
        raise ComexioDataError(f"OS update check carries no release version: {_excerpt(field)}")
    return OsUpdate(release_version=match.group(1))


def version_tuple(version: str) -> tuple[int, ...] | None:
    """A dotted version as numbers ("11.1.6" -> (11, 1, 6)), None if it is not one."""
    if _VERSION_RE.fullmatch(version) is None:
        return None
    return tuple(int(part) for part in version.split("."))


def is_newer_version(offered: str, installed: str) -> bool:
    """Whether offered is a higher version than installed; False if either is not a dotted version.

    A shorter version counts as if padded with zeros ("11.2" equals "11.2.0"), so only a real difference counts.
    """
    new, old = version_tuple(offered), version_tuple(installed)
    if new is None or old is None:
        return False
    width = max(len(new), len(old))
    return new + (0,) * (width - len(new)) > old + (0,) * (width - len(old))


def parse_release_notes(page: str, version: str) -> tuple[str, ...]:
    """The plain-text entries listed under the heading of `version` on the download page, () if there are none.

    () also stands for a page that is not the download page: fetch_release_notes tells that apart (a page without
    any heading is an error there).

    The heading is ``<h4>11.1.6:</h4>`` followed by a ``<ul>``; markup inside the heading is tolerated. A version
    that is not a dotted number matches nothing. At most MAX_RELEASE_NOTE_ITEMS entries come back, each cut at
    MAX_RELEASE_NOTE_CHARS characters.
    """
    if version_tuple(version) is None:
        return ()
    reader = _ReleaseNotesReader(version)
    try:
        reader.feed(page)
        reader.close()
        reader.finish()
    except _BlockRead:
        pass
    except ValueError as err:
        # html.parser turns a numeric character reference with int(), which refuses one of more than 4300 digits.
        raise ComexioDataError("Release notes page holds an unreadable character reference") from err
    return tuple(reader.items)


class _BlockRead(Exception):
    """Raised by the reader to stop the parser as soon as the block of the version is complete.

    A signal, not an error, hence no `Error` suffix.
    """


class _ReleaseNotesReader(HTMLParser):
    """One pass over the page: the <li> texts of the <ul> that directly follows the <h4> of `version`.

    A flat state machine, so a hostile page costs time linear in its size (regular expressions with nested
    quantifiers over the open tags of the page do not). A nested list inside an entry ends the block at its first
    closing tag.
    """

    def __init__(self, version: str) -> None:
        super().__init__(convert_charrefs=True)
        self._version = version
        self.items: list[str] = []
        self._heading: list[str] | None = None
        self._armed = False  # the heading of the version was read, only whitespace may precede its <ul>
        self._in_list = False
        self._item: list[str] | None = None
        self._code: str | None = None  # the script or style element whose text is no note

    def finish(self) -> None:
        """Take the entry a page that ends inside its list left open."""
        self._flush_item()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._code = tag
        if tag == "h4":
            self._heading, self._armed = [], False
        elif tag == "ul" and self._armed:
            self._armed, self._in_list = False, True
        elif tag == "li" and self._in_list:
            self._flush_item()
            self._item = []
        elif self._heading is None:
            # a tag between the heading and its list (outside the heading) breaks the pairing
            self._armed = False

    def handle_endtag(self, tag: str) -> None:
        if tag == self._code:
            self._code = None
        if tag == "h4" and self._heading is not None:
            heading = _WHITESPACE_RE.sub(" ", "".join(self._heading)).strip().rstrip(":").rstrip()
            self._armed = heading == self._version
            self._heading = None
        elif tag == "li" and self._in_list:
            self._flush_item()
        elif tag == "ul" and self._in_list:
            self._flush_item()
            raise _BlockRead

    def handle_data(self, data: str) -> None:
        if self._code is not None:
            return
        if self._heading is not None:
            self._heading.append(data)
        elif self._item is not None:
            self._item.append(data)
        elif data.strip():
            self._armed = False

    def _flush_item(self) -> None:
        if self._item is None:
            return
        text = _plain_text("".join(self._item))
        self._item = None
        if text:
            self.items.append(text)
            if len(self.items) >= MAX_RELEASE_NOTE_ITEMS:
                raise _BlockRead


async def fetch_release_notes(session: aiohttp.ClientSession, version: str) -> tuple[str, ...]:
    """The release notes of `version` from the manufacturer's download page, () if the page lists none.

    `session` must not be the Comexio session: it would hand its login cookie to another host. Raises
    ComexioConnectionError if the page cannot be reached or answers with an error status and ComexioDataError if
    the answer is longer than MAX_RELEASE_NOTES_PAGE_BYTES.
    """
    # aiohttp does not decompress: the byte cap counts what comes over the wire and the inflated size is capped below
    # (a compressed bomb must not be allocated before any cap applies).
    try:
        async with session.get(
            RELEASE_NOTES_URL,
            timeout=aiohttp.ClientTimeout(total=RELEASE_NOTES_TIMEOUT_SEC),
            max_redirects=MAX_RELEASE_NOTES_REDIRECTS,
            headers={"Accept-Encoding": "gzip, identity"},
            auto_decompress=False,
        ) as resp:
            if resp.status != 200:
                raise ComexioConnectionError(f"Release notes page answered with status {resp.status}")
            encoding = resp.headers.get("Content-Encoding", "identity").strip().lower()
            raw = await _read_capped(resp)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ComexioConnectionError(f"Release notes page not reachable: {type(err).__name__}") from err
    page = _inflate(raw, encoding).decode("utf-8", errors="replace")
    if _HEADING_RE.search(page) is None:
        # Not the download page (a consent, error or challenge page, or a redesign): "no notes" would hide that.
        raise ComexioDataError(f"Release notes page ({len(page)} chars) lists no version heading")
    return parse_release_notes(page, version)


async def _read_capped(resp: aiohttp.ClientResponse) -> bytes:
    """The body of resp; ComexioDataError once it exceeds MAX_RELEASE_NOTES_PAGE_BYTES."""
    chunks: list[bytes] = []
    received = 0
    async for chunk in resp.content.iter_chunked(_READ_CHUNK_BYTES):
        received += len(chunk)
        if received > MAX_RELEASE_NOTES_PAGE_BYTES:
            raise ComexioDataError(f"Release notes page is longer than {MAX_RELEASE_NOTES_PAGE_BYTES} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _inflate(raw: bytes, encoding: str) -> bytes:
    """raw as plain bytes: gzip is inflated with the same cap, identity passes, any other coding is refused."""
    if encoding in ("", "identity"):
        return raw
    if encoding not in ("gzip", "x-gzip"):
        raise ComexioDataError(f"Release notes page uses the unsupported content coding {encoding!r}")
    inflater = zlib.decompressobj(wbits=zlib.MAX_WBITS | 16)
    try:
        data = inflater.decompress(raw, MAX_RELEASE_NOTES_PAGE_BYTES + 1)
    except zlib.error as err:
        raise ComexioDataError("Release notes page is not valid gzip data") from err
    if len(data) > MAX_RELEASE_NOTES_PAGE_BYTES or inflater.unconsumed_tail:
        raise ComexioDataError(f"Release notes page is longer than {MAX_RELEASE_NOTES_PAGE_BYTES} bytes")
    if not inflater.eof:
        # zlib does not raise for a stream that ends early: a cut-off page would be read as one without notes.
        raise ComexioDataError("Release notes page is truncated gzip data")
    return data


def _plain_text(text: str) -> str:
    """Decoded text with whitespace collapsed and shortened."""
    text = _WHITESPACE_RE.sub(" ", text).strip()
    if len(text) > MAX_RELEASE_NOTE_CHARS:
        return text[: MAX_RELEASE_NOTE_CHARS - len(_ELLIPSIS)].rstrip() + _ELLIPSIS
    return text


def _excerpt(value: Any, limit: int = 200) -> str:
    """Short repr of an unexpected payload for an error message."""
    text = repr(value)
    return text if len(text) <= limit else f"{text[:limit]}..."
