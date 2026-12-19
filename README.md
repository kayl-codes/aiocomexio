# aiocomexio

Asyncio-native Python client for the [Comexio IO-Server](https://www.comexio.com/), a local
building-automation controller.

No dependency on Home Assistant or any other framework — usable as a standalone library. It will
provide the communication layer of the
[homeassistant-comexio](https://github.com/kayl-codes/homeassistant-comexio) integration.

> **Status: stable.** The code was moved over from the integration step by step and is in use there. It covers:
> admin login, read access (including live values of physical IOs and system info — free
> storage, time server settings, uptime), value writes, the Web-IO
> lifecycle (including the command protocol, HTTP or HTTPS), marker / KNX object management and
> function plan editing — plans, elements, wires, block instance settings, scene blocks and
> Quantum modules with their configs, run / stop, 1-Wire sensors, Doorstation detection with a
> camera snapshot, the settings of an extension (its IP address), the Comexio OS update (check for a new version,
> its release notes, install it and follow the progress), the configuration download
> (`ComexioClient`, `aiocomexio.os_update`), admin page scraping (`aiocomexio.scrape`), config parsing
> (`aiocomexio.config`, including Quickbus devices such as Multitouch panels and their IOs), KNX
> DPT tables (`aiocomexio.knx`), Web-IO command builders (`aiocomexio.webio`, with separate
> classes for Quickbus IOs and 1-Wire sensors), function plan rendering
> (with block settings in the hover text) and diffing (`aiocomexio.function_plan`) and the
> block-type reference catalog that resolves Comexio catalog ids per server by stable key
> (`aiocomexio.reference_catalog`). The API may still change.

## Installation

```bash
pip install aiocomexio
```

## Usage

The client works on an `aiohttp.ClientSession` you create and close yourself.
`session_kwargs()` gives it the settings Comexio needs (a cookie jar that keeps the admin
login for an IP-address host, a request timeout; `progress_log_interval=10` adds a "still
waiting" log line for slow requests). The result always carries `trace_configs` (the library's
own, which let the client tell a dropped connection from a refusal in its debug line): pass your own
trace configs to `session_kwargs(trace_configs=[...])`, not to `aiohttp.ClientSession` as well, or
Python raises a `TypeError` for the duplicate keyword. Comexio closes a connection that has been idle for about 6 s, aiohttp keeps one for 15 s, so a request in
between meets a closed connection ("Server disconnected"). How long an idle connection is kept is a setting of
the connector, not of the session: build it with `aiohttp.TCPConnector(**connector_kwargs())` (a keep-alive of
`DEFAULT_KEEPALIVE_TIMEOUT_SEC`, 3 s; `connector_kwargs(keepalive_timeout=...)` for another) and pass it as
`aiohttp.ClientSession(connector=...)`. Give every client its own session: `login()` clears the
session's cookie jar. Several tasks can share one client while it logs in: `login()` waits for
the requests already in flight (at most 60 s), and requests that come up meanwhile wait until the
login is done, so renewing the session does not cut them off. Two exceptions: a request still
running after those 60 s may fail as not logged in, and requests that waited for a login that
failed or was cancelled may run without an admin session. Marker and KNX writes
(`set_marker_value`, `set_knx_value`) go through Comexio's `/api/` with a separate API user: pass
`api_username` / `api_password` to the client.
`set_io_value` sends only the relay and dimmer outputs (`Q1`, `Q2`, …) and the Dali groups
(`DG1`, …) to `/api/`, which refuses nearly every other IO. It writes the others (the 0-10 V
analog outputs `AO1`, …, and the IOs Comexio writes itself, such as a Multiroom-Server's
`Alarm1` or a Touchpanel's `Bright1`) over the admin session like Comexio's own IO page, so
they need a `login()` first
(`io_written_over_admin_session(identifier)` tells which IOs). Do not pass Quickbus IOs to
`set_io_value`: their identifiers repeat across devices, so they cannot be addressed by name.
Every call either returns data or raises a `ComexioError` subclass
(`ComexioAuthenticationError`, `ComexioConnectionError`, `ComexioResponseError`,
`ComexioDataError`, `ComexioRequestRejectedError` for a write the server refused,
`ComexioCreatedWithoutIdError` for a create the server confirmed but whose id could not be read
back — the object exists, do not create it again, and `ComexioInsecureTransportError` for
`get_api_settings(require_https=True)` on a client without a pinned certificate, raised before any
request). One exception: the value setters raise a
plain `ValueError`, which is not a `ComexioError`, for a non-finite float (`nan`, `inf`) before
sending anything — catch it separately if your values can be non-finite.

An answer is read up to 16 MiB (the largest one measured on an installation with 30 function plans is
865 KiB); a successful answer that is longer, or that the device sends compressed although every request
asks for `Accept-Encoding: identity`, is refused with `ComexioDataError`, never cut. An error-status answer
sent compressed keeps its status (`ComexioResponseError`); its
`body` is then not the page but the note `('gzip'-encoded body not read)`, naming the coding. The one exception is
the credentials POST of `login()`: its answer is not read at all (the admin page that follows decides whether
the login worked), so neither its size nor its coding can fail the login. The request was
sent by then, so for a write a `ComexioDataError` does not prove it failed — as with `ComexioConnectionError`,
look at the object before repeating a create. An answer is decoded with its declared charset, else UTF-8: a
declared charset that is no text encoding (`hex`, `zlib`, ...) or that transforms the page instead of reading it
(`unicode_escape`, `raw_unicode_escape`, `punycode`, `idna`) counts as undeclared, and a
`fallback_charset_resolver` of an injected `aiohttp.ClientSession` is not consulted.

### Reusing a login across restarts

A full `login()` takes about 5 s (Comexio's own computing time). A caller that restarts often can keep the session
and skip it: `ComexioClient.session_cookie()` returns the value of the admin session cookie (`None` without a
login), and `await ComexioClient.restore_session_cookie(value)` puts it into the cookie jar of a new client, before
its first request. Nothing is sent by the restore. Comexio accepts the cookie from another connection (the session is
not bound to a TCP connection), and several sessions run side by side, so a login elsewhere does not end it.

```python
cookie = client.session_cookie()  # after `await client.login()`; keep it where credentials are kept

new_client = ComexioClient(host, username, password, session=new_session)
await new_client.restore_session_cookie(cookie)
if not await new_client.is_logged_in():  # False: Comexio served the login form, the session has ended
    await new_client.login()
```

How long Comexio keeps a session is not known to the library: try the cookie and log in again when it is refused.
`is_logged_in()` is the cheap way to ask, and it works in any UI language of Comexio. A
read made with an ended session never returns an empty result: Comexio answers with its login form, and the read
raises `ComexioAuthenticationError`. The reads that parse JSON or a scraped page (`get_live_states`,
`get_io_live_states`, `get_raw_config`, `get_bus_workload`, `get_onewire_status`, `get_knx_dpt_catalog`) recognise
that form by its German heading "Anmeldung", so with another UI language they raise `ComexioDataError` instead (the
reads of admin pages and `is_logged_in()` find it by its submit button in any language). A caller that cannot rule
out a non-German UI asks `is_logged_in()` after such a `ComexioDataError`. Neither method sends the password, and
`login()` after a restore clears the jar as always.

`restore_session_cookie` takes the session like `login()` does: it waits for a running login and for the requests in
flight (at most 60 s, as `login()` does), and a request made meanwhile waits until the cookie is in the jar (the
restore is `async` for that reason).
A value that is no `str` is a `TypeError`; an empty one, one longer than 128 characters or one with a character a
cookie value cannot carry unquoted (whitespace, `"`, `,`, `;`, `=`, `/`, backslash, control and non-ASCII
characters) is a `ValueError`, raised before anything changes. `session_cookie()` returns `None` for a cookie that
would be refused, so what it returns can always be restored. A session made without `session_kwargs()` drops the
cookies of a bare IP address, which the restore reports as a `RuntimeError`.

**The cookie is a credential** (the whole admin session): store it like the password, and keep it out of logs,
diagnostics and error texts. The library never writes it anywhere, and no error text, `repr` or log line of the client
contains it.

### HTTPS with a pinned certificate

Comexio serves HTTPS with a self-signed certificate, so the client pins its SHA-256 fingerprint
instead of verifying a CA. `fetch_certificate_fingerprint(host)` reads it from a bare TLS
handshake — no HTTP request, no credentials. Pass it as `fingerprint=` and every request goes over
HTTPS; a server presenting any other certificate raises `ComexioCertificateMismatchError` (not a
`ComexioConnectionError`: retrying cannot help, the certificate was replaced or something else
answers) before the request that met it is sent — if that request was a redirect hop, the hops
before it did reach the pinned server. Without `fingerprint` the client uses plain HTTP and
follows redirects only on the Comexio server: on the same scheme, host and port, or on to HTTPS on
port 443 of the same host. A redirect anywhere else (another host, or another port of the same
host) raises `ComexioResponseError` before anything is sent there. A redirect on to HTTPS checks
the certificate against the system's CAs, so Comexio's self-signed one fails there with
`ComexioConnectionError` — pin it instead.

Fetching the fingerprint is trust on first use: whatever answers that one handshake gets pinned.
So fetch it **once, at setup**, store it, and pass the stored value on every later start —
fetching it anew on each start would accept whatever certificate answers. If you want to rule out
an impostor at setup too, compare `format_fingerprint()` with the SHA-256 value Comexio's admin
page lists under its certificate hashes. A pinned client follows redirects only within its HTTPS
origin (same scheme, host and port). For a host name that resolves to several addresses, aiohttp
reports only the last failure, so a mismatch there can arrive as `ComexioConnectionError`; compare
a fresh `fetch_certificate_fingerprint()` with the pin to tell the two apart.

`fetch_certificate(host)` runs the same handshake and returns a `CertificateInfo` with the
`fingerprint`, the certificate's validity period (`not_valid_before`, `not_valid_after`, UTC), its
`issuer` (RFC 4514 string, e.g. `CN=Comexio LAN CA`) and its `authority_key_id` (the Authority Key
Identifier as lowercase hex). Use it to see when Comexio will replace the pinned certificate: the dates
belong to your pin only when `info.fingerprint` equals it. `info.fingerprint` is always 64 lowercase hex
digits, so compare it with `normalize_fingerprint(pin)` when the pin may be spelled otherwise (uppercase,
with colons). A certificate whose dates cannot be read keeps its fingerprint and gets `None` for both
dates (never read `None` as "does not expire"). That is the case for a certificate that does not parse as
X.509, and also for one that `cryptography` only warns about when the process runs with warnings as errors
(`-W error`): the library leaves the warning filters alone. A certificate over 64 KiB keeps its dates, but its
issuer and authority key identifier are `None`, because reading them parses every extension. `issuer` and `authority_key_id` are `None`
when they cannot be read, `authority_key_id` also when the certificate has no key identifier, and both are
`None` when the certificate does not parse at all (the dates are unknown then too); `None` is unknown, not a
value two certificates share. Both fields are copied from the certificate itself, so
equal values show a match, not that the same CA signed both certificates. To compare two of them,
use `same_authority(first, second)`: it returns `True` only when both certificates have a known issuer
and a known authority key identifier and the two are equal, and `False` whenever either side is unknown.
`certificate_info(der)` does the same for certificate bytes you already hold. Why the dates are
missing is logged by `fetch_certificate` as a warning on every call; `certificate_info` logs the cause
at DEBUG only, so a caller of it that wants to know checks for `None` itself.

```python
import asyncio

import aiohttp

from aiocomexio import (
    ComexioClient,
    connector_kwargs,
    fetch_certificate_fingerprint,
    format_fingerprint,
    session_kwargs,
)
from aiocomexio.config import parse_config

HOST = "192.168.0.20"


async def setup() -> str:
    """Run once: read the fingerprint, check it, store it with the rest of your configuration."""
    fingerprint = await fetch_certificate_fingerprint(HOST)
    print("Comexio certificate:", format_fingerprint(fingerprint))
    return fingerprint


async def main(stored_fingerprint: str) -> None:
    """Every later start: use the stored fingerprint, never a freshly fetched one."""
    connector = aiohttp.TCPConnector(**connector_kwargs())
    async with aiohttp.ClientSession(connector=connector, **session_kwargs()) as session:
        client = ComexioClient(HOST, "admin", "secret", session=session, fingerprint=stored_fingerprint)
        await client.login()
        raw = await client.get_raw_config()
        config = parse_config(raw.variables, io_types=raw.io_types, io_input_types=raw.io_input_types)
        print(len(config["markers"]), "markers on Comexio", raw.comexio_version)


asyncio.run(main(stored_fingerprint="<the value setup() returned>"))
```

### 1-Wire sensors

The three 1-Wire calls all need the admin session (`login()` first):

- `get_onewire_device_count()` counts the 1-Wire devices on the IO home page. `0` means there
  are none, so the status poll can be skipped. The count and the status request are separate
  requests with no shared snapshot: a sensor added between them can already appear in the current
  status, and a sensor added after both is seen by the next poll.
- `get_onewire_sensors()` returns the active configured sensors keyed by address (`OT1`, `OH3`, …);
  inactive entries are left out. An active entry without a usable `Prefix` or `Id` is skipped (and
  logged); if active entries exist but none is usable, the call raises `ComexioDataError`. Two
  active entries with the same address collapse to one: the later one wins (logged). Two entries
  with the same `Id` but different prefixes both stay, and a warning is logged, because a function
  plan names a sensor by its `Id` alone. It costs one config fetch.
- `get_onewire_status()` returns the live state of the sensors Comexio reports, keyed by address.
  It is read from Comexio's 1-Wire monitor, which is not an official interface, so a changed answer
  raises `ComexioDataError`. An item without an address is skipped (and logged), so a sensor can be
  missing from the map; if the answer has items but none has an address, the call raises
  `ComexioDataError`. Two items with the same address collapse to one, the later one wins (logged).
  Compare the keys with `get_onewire_sensors()` if you need every sensor.

Each `OneWireStatus` has `visible` (False: the sensor was not found), `online` (False: read error,
for example a CRC error) and `value` (the reading as a float). `value` is `None` if there is none,
if it is not finite, or if it is not a number at all (that case is logged). `ok` is True only when
the sensor is visible and online. A read error can still carry a value, so check `ok` before
trusting `value`.

```python
import asyncio

import aiohttp

from aiocomexio import ComexioClient, connector_kwargs, session_kwargs


async def report_1wire_problems(client: ComexioClient) -> None:
    """Print the sensors whose status says not found or read error (not the ones missing from it)."""
    if not await client.get_onewire_device_count():
        return
    for address, status in (await client.get_onewire_status()).items():
        if not status.ok:
            print(address, "read error" if status.visible else "not found")


async def main(stored_fingerprint: str) -> None:
    connector = aiohttp.TCPConnector(**connector_kwargs())
    async with aiohttp.ClientSession(connector=connector, **session_kwargs()) as session:
        client = ComexioClient("192.168.0.20", "admin", "secret", session=session, fingerprint=stored_fingerprint)
        await client.login()
        await report_1wire_problems(client)


asyncio.run(main(stored_fingerprint="<the value setup() returned>"))
```

The status is for spotting broken sensors. To get the values pushed, build Web-IO commands for the
sensors. `config.parse_config` does not read them, so add them under the key `"onewire"` of the
parsed config. Take them from the same config fetch, with
`onewire.parse_onewire_config(raw.variables["FubModules"])`: `get_onewire_sensors()` fetches a config
of its own, which can differ if the 1-Wire setup changes in between. Then `webio.build_webio_commands` (or
`generate_webio_json` with `WebioClass.ONEWIRE`, class `<webio name> [1Wire]`) builds one command per
sensor:

- The command is named `HA 1Wire <address>`.
- It pushes `{"id": "<address>", "value": …, "type": "onewire"}`.
- An analog sensor gets the generic analog range and a digital one gets 0/1.
- A sensor of unknown kind gets no command.

In a function plan, a sensor is element type 12 with its `config_id` as `ref_id`. Wire it to its
command like a marker. To show the sensors by name in `function_plan.render_plan_svg`, pass
`onewire_by_id`: the sensors keyed by `str(config_id)`, each `{"name": …, "address": …, "type":
sensor.kind, "value": …}`. Without it a sensor renders as `1-Wire ref=<config_id>`. A plan
cannot tell apart sensors that share an `Id` under different prefixes (`parse_onewire_config` logs
them): leave such an Id out of the map, and its elements render as `1-Wire ref=<config_id>`
instead of showing one of the sensors.
`render_flow_svg` takes the same map (and `knx_by_id`) for its box labels. A value that is not
finite (`nan`, `inf`) shows as no value.

### Doorstation

A Comexio Doorstation is an extension of the IO-Server with a camera. Its IOs (`PIR1`, the bell
buttons `DI1`–`DI3`, `NameLED1`, …) come through `config.parse_config` like those of any other
extension. The camera calls need the admin session (`login()` first):

- `get_doorstations()` reads the IO home page and returns the Doorstations keyed by extension id.
  Each `Doorstation` has `ext_id`, `camera_id` and `name` (the extension name from the tile's `data-extname`, or, for
  a Doorstation found by its button, from its edit form; `None` if there is none). An empty map means the page lists extensions but no Doorstation; a page with neither
  the device counters of its extension blocks (the ones `get_onewire_device_count()` reads) nor an
  element with a non-empty `data-camera_id` raises `ComexioDataError`. An element with a `data-camera_id` but
  no `data-extid` at all is skipped by that first pass without an error. Elements that carry a `data-extid` and a
  non-empty `data-camera_id`, but where one of the two is not a positive integer, are skipped (and logged); if there
  are such elements but none is usable, the call raises `ComexioDataError`.
  Detection follows the IO home page: on Comexio OS 11.0.2 the camera-tile elements of a Doorstation tab carry
  `data-extid`, `data-extname` and `data-camera_id`. Comexio OS 11.1.5 serves the tile without any of them (the
  picture is loaded by script); the only element that still names both ids is the "delete pictures" button
  (`id="delete_doorstation_pictures_<extension id>"`, `data-camera_id`). Such a button, in an extension no tile
  named, makes that extension a candidate, and the client reads the extension's edit form (`get_extension`): it is a
  Doorstation when the form says type 16 **and** carries a serial number or a usable IP address (`ExtensionInfo.ip`).
  A cameraless dummy Doorstation renders the same button but has neither (no serial, `local` as its location), so it
  is left out (logged at DEBUG). A button with the id form
  `delete_doorstation_pictures_<digits>` whose ids are unusable (a missing `data-camera_id` included) names no
  candidate and is logged (WARNING; DEBUG for an empty camera id). An element of another id form is not told from the
  other elements that carry a `data-camera_id` (every camera tile does) and gets no button-specific log, only the
  generic DEBUG line for elements without a `data-extid`. Limits: a real Doorstation that was only learned
  offline and has no IP address entered looks like a dummy; a real one without a camera is reported. A read error of
  the form propagates, so a caller keeps the Doorstations it knew instead of getting a partial result; each call
  reads one form per candidate (the library caches nothing).
- `get_extension(ext_id)` reads the edit form of one extension (`/admin/extension/edit/?id=<ext_id>&json_return=true`,
  which answers with the HTML of the form, not JSON) and returns an `ExtensionInfo`: `ext_id`, `type_id`
  (`DOORSTATION_TYPE_ID`, 16, for a Doorstation; `is_doorstation` tells), `name` and `serial` (`None` if empty; an
  extension learned offline has no serial), `location` (the raw "IP-Adresse (optional)" field, `None` if the input has
  no value) and `ip`: that field as a usable IPv4 address, `None` for `local`, a host name, IPv6 or anything else
  (`location` tells them apart). A Doorstation with an address of its own is the device that serves the camera
  stream (the exact stream URL is not read from the form). The login rows of the form (user name, password) are
  never read. An id Comexio does not know (it answers with the form for a new
  extension) or a form without the address field raises `ComexioDataError`, the login form
  `ComexioAuthenticationError`, an `ext_id` that is no positive int `TypeError` / `ValueError`.
- `doorstation_stream_url(camera_id)` is the URL of the camera's MJPEG stream on the IO-Server
  (`/proxy/cam/<camera_id>/`, `multipart/x-mixed-replace`, one JPEG per part).
- `get_doorstation_snapshot(camera_id)` returns the current image: the first complete JPEG of that
  stream, read with the admin session. A stream without a frame within 10 seconds, or one that breaks
  off, raises `ComexioConnectionError`; one that ends or passes 4 MB without a frame (a frame must end
  within the first 4 MB; bytes past it are not kept), a malformed frame (also one with an empty scan
  or one that ends before its first scan), or a stream sent compressed (it is asked for unencoded and
  never decompressed, so the 4 MB cap holds) raises `ComexioDataError`; the login form raises
  `ComexioAuthenticationError`.

- `get_doorstation_pictures(ext_id)` lists the pictures the Doorstation stored for a bell press or
  motion (`POST /board/doorstation/getPictureList`, form field `cameraId` = the extension id, admin
  session). It returns `DoorstationPicture` objects (`name`, `kind`, `taken_at`), the newest first
  (the order of Comexio's answer is not known, so the list is sorted here); an empty tuple means none
  stored. The `kind` is a `DoorstationPictureKind`: `BELL` (`..._bell.jpg`), `MOTION` (`..._pir.jpg`),
  `SCREENSHOT` (a name that holds `shot`, a picture taken by hand) or `OTHER`. `taken_at` is the moment
  in the file name (`YY-MM-DD-HH-MM-SS_<kind>.jpg`) as a naive `datetime`: it is the Doorstation's own
  clock and carries no time zone; it is `None` for a name without a valid moment. Only plain file names
  are kept (ASCII letters, digits, `.`, `_`, `-`, at most 128 characters in all, `.jpg` included): the names
  come from the device and go into a URL path, so anything else is dropped, counted in one warning
  (never quoted). An answer that is not a JSON array, one longer than 1 MiB (the read stops there), or a
  list in which no entry is a usable name, raises `ComexioDataError` (an error message never quotes the
  answer); `null` and an empty answer mean no picture. The login form raises `ComexioAuthenticationError`, a bad `ext_id` `TypeError` /
  `ValueError` before a request.
- `get_doorstation_picture(ext_id, name)` returns one stored picture as JPEG bytes, read through the
  IO-Server's file proxy (`/proxy/file/<ext_id>/images/doorstation/<name>`) with the admin session. It
  raises `ComexioConnectionError` when the read takes longer than 10 seconds, `ComexioResponseError`
  for an error status, `ComexioDataError` for a picture over 4 MiB, an answer that is no complete JPEG
  from its first byte (a scan with no frame header before it is none either), or one sent compressed (it
  is asked for unencoded and never decompressed), and `ComexioAuthenticationError` for the login form. A `name` that is not a plain `.jpg` file name raises
  `ValueError` before a request. `doorstation_picture_file_path(name)` is the path of the same file on
  the Doorstation itself (`/images/doorstation/<name>`, reportedly served without a login).

The Doorstation serves the same stream under its own address, reportedly without a login. If you
use it, keep the Doorstation in a network segment that only trusted hosts can reach. The picture list
and the file paths are read from the page logic of Comexio OS 11.1.5 and not yet checked against a
Doorstation with stored pictures; whether the proxy serves a picture without a login is not known.

### Comexio OS update

The client reads the version Comexio offers, can start the installation and follow it. All calls need the admin
session (`login()` first), except `fetch_release_notes`, which does not talk to Comexio at all.

- `check_os_update()` returns `OsUpdate(release_version)`, the version on the release channel ("11.1.6"; the beta
  channel is ignored). Comexio asks its update server for it, which takes about 8 s: call it a few times a day, never
  on a regular poll. An answer that is no JSON, reports no success or names no version raises `ComexioDataError`.
- `is_newer_version(offered, installed)` compares two dotted versions as numbers, a shorter one padded with zeros
  (`"11.2"` equals `"11.2.0"`). It is `False` when either is no dotted version, so an unreadable text never reads as
  an update. `version_tuple(version)` gives the numbers, or `None`.
- `fetch_release_notes(session, version)` reads the entries listed for `version` on the manufacturer's public
  download page and returns them as a tuple of plain-text strings (`()` if the page lists none).
  `parse_release_notes(page, version)` does the same for a page you already hold. Pass **your own** session, never the
  one that holds the Comexio login cookie: it would hand that cookie to another host. The page is untrusted: the read
  is capped (2 MiB, also after inflating), only text comes back (no markup), at most 20 entries of 200 characters.
  A page that cannot be reached or answers with an error status raises `ComexioConnectionError`; a page that is too
  long, uses a coding other than gzip, or lists no version heading at all raises `ComexioDataError`.
- `start_os_update(connected=False)` installs the offered release (the dashboard's "install now");
  `connected=True` updates the connected extension modules too. A refusal by Comexio raises
  `ComexioRequestRejectedError`. **The start is sent once and never repeated**, so a start that Comexio took but did
  not answer cannot become two. After `ComexioConnectionError`, `ComexioResponseError` or `ComexioDataError` it is
  unknown whether the installation began: ask `get_os_update_status()` before any second start.
- `get_os_update_status()` returns `OsUpdateStatus(running, info)`: whether Comexio is installing, with its own
  progress text (whitespace folded, at most 2000 characters, possibly empty). `running=False` does not prove success
  (it also means not started or failed): only a changed version does, which `get_server_version()` reads (the
  dashboard's "current version" text, as Comexio words it).
- Comexio restarts at the end of the installation, so these two reads fail until it is back, with
  `ComexioConnectionError`, `ComexioResponseError`, `ComexioDataError` or `ComexioAuthenticationError` (the restart
  ends the session). After a confirmed start treat that as progress, not as an error: poll (the dashboard does every
  2.5 s), log in again once Comexio answers and compare `get_server_version()` with the offered version.

```python
from aiocomexio import fetch_release_notes, is_newer_version

offered = (await client.check_os_update()).release_version
if is_newer_version(offered, installed_version):
    notes = await fetch_release_notes(my_own_session, offered)
    await client.start_os_update()
```

The calls are read from the dashboard scripts of Comexio OS 11.1.5 and not run against a live update.

### Configuration download

`download_configuration(day=None)` returns the configuration the dashboard offers as "download configuration" (a
`.cfg` file, ~850 KB, which is gzip data) as bytes, unchanged: save it as it is. It sends the dashboard's own form
(today's date, or `day`), needs the admin session and takes about 7 s. **The file holds the installation's
passwords**: keep it like a secret and never log it. Nothing is repeated after a failure. A read over 60 s raises
`ComexioConnectionError`, an error status `ComexioResponseError`, the login form `ComexioAuthenticationError`. A file
over 16 MiB, a compressed answer and anything that is not exactly one complete, intact gzip file (an error page, a
cut or damaged file, bytes after the end) raise `ComexioDataError`, which is also what a beta version of Comexio OS
ends in (it does not let its configuration be downloaded). The anonymised variant of the dashboard is for error analysis, not a backup, and is not covered.

```python
configuration = await client.download_configuration()
Path("Konfiguration.cfg").write_bytes(configuration)
```

## Development

```bash
pip install -e ".[dev]"
pre-commit install

ruff check .            # lint
ruff format --check .   # formatting check; drop --check to auto-format
mypy                    # strict type check (src/aiocomexio)
pytest                  # tests
```

## License

[MIT](LICENSE)
