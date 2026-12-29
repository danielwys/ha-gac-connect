"""Shared helpers: build a client without blocking the event loop.

The library loads its key material from a bundled file when a client is first
constructed. That is synchronous file I/O, so it must run in the executor rather
than on the event loop.

Every client (config entries and sign-in flows alike) passes the library's
process-wide request limiter. Its state is kept in Home Assistant's storage and
restored before the first client is built, so a restart does not reset the
budgets or cut short a pause the service asked for.
"""

from __future__ import annotations

import asyncio
import inspect

import aiohttp
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

import gac_connect.client as gac_client_module
import gac_connect.const as gac_const_module
from gac_connect.const import PROFILE_MATERIAL, RECOVERY_PAUSE, REGIONS
from gac_connect.keys import Material, load_material
from gac_connect.limits import DEFAULT_LIMITER
from gac_connect.session import TokenStore

from .api import GacClient
from .const import DOMAIN, GAC_APP_VERSION

LIMITS_KEY = f"{DOMAIN}.request_limits"
_LIMITS_READY = f"{DOMAIN}_limits_ready"


async def async_setup_limits(hass: HomeAssistant) -> None:
    """Restore the request limiter's state (once per run) before any client exists."""
    task: asyncio.Task | None = hass.data.get(_LIMITS_READY)
    if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
        task = hass.data[_LIMITS_READY] = hass.async_create_task(_restore_limits(hass))
    await asyncio.shield(task)  # a caller that gives up does not cancel the restore


async def _restore_limits(hass: HomeAssistant) -> None:
    # Home Assistant keeps the limiter's state in its own storage (below) rather than
    # the library's default state file, which would mean file I/O on the event loop.
    DEFAULT_LIMITER.state_path = None
    store: Store[dict] = Store(hass, 1, LIMITS_KEY)
    try:
        data = await store.async_load()
    except Exception:  # noqa: BLE001 — unreadable storage
        data = False
    if data is not None and not DEFAULT_LIMITER.import_state(data):
        # Saved limits exist but cannot be read, so any pause in them is unknown: pause
        # conservatively instead of starting afresh.
        DEFAULT_LIMITER.hold(RECOVERY_PAUSE, "the saved request limits could not be read")

    @callback
    def _changed(urgent: bool) -> None:
        if urgent:  # a pause the service asked for is written straight away
            hass.async_create_task(store.async_save(DEFAULT_LIMITER.export_state()))
        else:
            store.async_delay_save(DEFAULT_LIMITER.export_state, 10)

    DEFAULT_LIMITER.on_change = _changed


# Zones HA reports when none was chosen; the car's region is then the better guess.
_UNSET_ZONES = frozenset({"UTC", "Etc/UTC", "GMT", "Etc/GMT", "Universal", "Etc/Universal", "Zulu", "Etc/Zulu"})


async def async_client_timezone(hass: HomeAssistant, region: str) -> str:
    """HA's time zone for charge schedules and request headers, else the region's own.

    The region table has one zone per country, which is wrong for much of a country
    that spans several (Australia, Brazil, Mexico, ...); HA's zone is where the car
    most likely is. A zone that looks unset (UTC) or unknown falls back to the
    region's. The zone is loaded here, off the event loop, before the client uses it.
    """
    zone = hass.config.time_zone
    if isinstance(zone, str) and zone not in _UNSET_ZONES and await dt_util.async_get_time_zone(zone) is not None:
        return zone
    zone = REGIONS[region]["tz"]
    await dt_util.async_get_time_zone(zone)
    return zone


def _version_key(value: object) -> tuple[int, ...]:
    if not isinstance(value, str) or not value.strip():
        return ()
    parts = value.strip().split(".")
    if not all(part.isdigit() for part in parts):
        return ()
    return tuple(int(part) for part in parts)


def advertised_app_version() -> str:
    """The app version to send: the newer of the library's default and ours."""
    library = getattr(gac_client_module, "APP_VERSION", "")
    if _version_key(library) >= _version_key(GAC_APP_VERSION):
        return library
    return GAC_APP_VERSION


def _apply_app_version() -> dict[str, str]:
    """Make the client advertise a version GAC accepts for SMS code sends.

    gac-connect 0.5.0 hardcodes APP_VERSION = "2.0.25". GAC refuses code sends
    (1004002015 / "try again later (1001)") from versions it considers old. The
    header is not signed (see gac_connect.signing.MAIN_FIELDS), so raising it
    does not invalidate requests. Prefer the library's app_version argument
    when a release provides one (PR wattferry/gac-connect#7); otherwise patch
    the module constant its request builders read.
    """
    version = advertised_app_version()
    if "app_version" in inspect.signature(GacClient.__init__).parameters:
        return {"app_version": version}
    if version != getattr(gac_client_module, "APP_VERSION", None):
        gac_client_module.APP_VERSION = version
        gac_const_module.APP_VERSION = version
    return {}


async def async_build_client(
    hass: HomeAssistant,
    region: str,
    http: aiohttp.ClientSession,
    store: TokenStore | None = None,
) -> GacClient:
    await async_setup_limits(hass)
    # A region may run on a separate national app's backend (see gac_connect's
    # "profile" mechanism), which needs that profile's own material bundle, not
    # GAC International's — passing the wrong one here signs every request with
    # the wrong key and the backend rejects it outright.
    bundle = PROFILE_MATERIAL[REGIONS[region]["profile"]]
    material: Material = await hass.async_add_executor_job(load_material, bundle)
    version_kwargs = _apply_app_version()
    return GacClient(region, http, store, material=material,
                     timezone=await async_client_timezone(hass, region), **version_kwargs)
