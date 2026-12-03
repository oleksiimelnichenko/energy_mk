"""Data update coordinator for Energy MK."""
from __future__ import annotations

from datetime import datetime, timedelta
import logging

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
import homeassistant.util.dt as dt_util

from .const import (
    API_URL,
    CONF_QUEUE_ID,
    CONF_SCAN_INTERVAL,
    CONF_WARNING_INTERVALS,
    DEFAULT_QUEUE_ID,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_WARNING_INTERVALS,
    DOMAIN,
    EVENT_OUTAGE_STARTED,
    EVENT_OUTAGE_WARNING,
    EVENT_POWER_RESTORED,
    EVENT_SCHEDULE_CHANGED,
    SLOT_MINUTES,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)

# Slot types published by the API. SURE_OFF appeared on 2026-11-03 alongside
# OFF; both are confirmed outages. Unknown future types are treated as OFF.
CONFIRMED_OUTAGE_TYPES = ("OFF", "SURE_OFF")
OUTAGE_TYPES = (*CONFIRMED_OUTAGE_TYPES, "PROBABLY_OFF")
KNOWN_TYPES = ("ON", *OUTAGE_TYPES)


def _parse_utc(value) -> datetime | None:
    """Parse an API/stored ISO timestamp ("...Z" allowed) to an aware UTC datetime."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return dt_util.as_utc(parsed)


def entry_option(entry: ConfigEntry, key: str, default):
    """Read a setting from options (UI-editable) with fallback to setup data."""
    if key in entry.options:
        return entry.options[key]
    return entry.data.get(key, default)


def floor_to_slot(utc: datetime) -> datetime:
    """Round a UTC datetime down to the nearest slot boundary."""
    floored = ((utc.hour * 60 + utc.minute) // SLOT_MINUTES) * SLOT_MINUTES
    return utc.replace(hour=floored // 60, minute=floored % 60, second=0, microsecond=0)


def next_block_start(
    slot_map: dict[datetime, str],
    after_utc: datetime,
    types: tuple[str, ...],
    continues: tuple[str, ...] | None = None,
) -> datetime | None:
    """Return the start of the earliest block of *types* beginning after *after_utc*.

    A block starts at a slot of *types* whose preceding slot is not of
    *continues* (default: *types*), so the remaining slots of a block already
    in progress are skipped. Pass a wider *continues* to also skip runs that
    only extend another kind of block, e.g. a PROBABLY_OFF tail of an OFF block.
    """
    slot_dur = timedelta(minutes=SLOT_MINUTES)
    boundary = types if continues is None else continues
    candidates = [
        dt
        for dt, t in slot_map.items()
        if dt > after_utc and t in types and slot_map.get(dt - slot_dur) not in boundary
    ]
    return min(candidates) if candidates else None


def slot_windows(
    slot_map: dict[datetime, str], start_utc: datetime | None = None
) -> list[dict]:
    """Merge consecutive slots of one type into ``{start, end, type}`` windows.

    Times are local ``HH:MM``. With *start_utc*, slots before it are left out.
    """
    slot_dur = timedelta(minutes=SLOT_MINUTES)
    windows: list[dict] = []
    window_start = window_type = prev_dt = None

    def _close() -> None:
        windows.append(
            {
                "start": dt_util.as_local(window_start).strftime("%H:%M"),
                "end": dt_util.as_local(prev_dt + slot_dur).strftime("%H:%M"),
                "type": window_type,
            }
        )

    for slot_dt in sorted(slot_map):
        if start_utc is not None and slot_dt < start_utc:
            continue
        slot_type = slot_map[slot_dt]
        if window_start is not None and (
            slot_dt != prev_dt + slot_dur or slot_type != window_type
        ):
            _close()
            window_start = None
        if window_start is None:
            window_start, window_type = slot_dt, slot_type
        prev_dt = slot_dt
    if window_start is not None:
        _close()
    return windows


def outage_block_end(slot_map: dict[datetime, str], outage_start: datetime) -> datetime:
    """Return the UTC datetime when the outage block beginning at *outage_start* ends."""
    end = outage_start + timedelta(minutes=SLOT_MINUTES)
    while slot_map.get(end) in OUTAGE_TYPES:
        end += timedelta(minutes=SLOT_MINUTES)
    return end


class EnergyMkCoordinator(DataUpdateCoordinator[dict[datetime, str]]):
    """Fetch outage schedule, build the slot map, and drive slot-boundary events.

    Besides polling the API, the coordinator re-evaluates state at every
    30-minute slot boundary, so the status/timestamp sensors and the
    outage_started/power_restored events are accurate to the slot edge
    instead of lagging behind the poll interval.
    """

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, session, entry: ConfigEntry) -> None:
        self._session = session
        self.queue_id: int = entry.data.get(CONF_QUEUE_ID, DEFAULT_QUEUE_ID)
        interval = entry_option(entry, CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=interval),
        )
        self._previous_state: str | None = None
        self._boundary_unsub: CALLBACK_TYPE | None = None
        self._warning_unsubs: list[CALLBACK_TYPE] = []
        self._unknown_types_logged: set[str] = set()
        # Last published version of this queue's schedule, kept across restarts
        # so a mid-day re-publication can be diffed (the API keeps no history).
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.queue_{self.queue_id}"
        )
        self._stored: dict | None = None
        self.revision_at: datetime | None = None

    async def _async_setup(self) -> None:
        """Load the last stored schedule version before the first refresh."""
        self._stored = await self._store.async_load()
        if self._stored:
            self.revision_at = _parse_utc(self._stored.get("revision"))

    def _stored_slot_map(self) -> dict[datetime, str]:
        if not self._stored:
            return {}
        return {
            dt: t
            for key, t in self._stored.get("slots", {}).items()
            if (dt := _parse_utc(key)) is not None
        }

    async def _async_update_data(self) -> dict[datetime, str]:
        try:
            async with self._session.get(API_URL, timeout=REQUEST_TIMEOUT) as resp:
                resp.raise_for_status()
                data = await resp.json()
        except Exception as err:
            # The published schedule extends hours ahead; while cached slots
            # still cover the future, keep serving them instead of flipping
            # all entities to unavailable on a transient API failure.
            # After a restart self.data is empty: fall back to the stored copy.
            now_utc = dt_util.utcnow()
            cached = self.data or self._stored_slot_map()
            if cached and max(cached) + timedelta(minutes=SLOT_MINUTES) > now_utc:
                _LOGGER.warning(
                    "energy_mk: API fetch failed (%s); serving cached schedule", err
                )
                return cached
            raise UpdateFailed(f"Error fetching energy_mk schedule: {err}") from err

        # Keyed by absolute UTC slot start time to avoid collisions across schedules
        # that share the same 1-48 time_series_id numbering.
        slot_map: dict[datetime, str] = {}
        schedules = data if isinstance(data, list) else data.get("schedules", [])
        schedule_ids = sorted(str(s.get("id")) for s in schedules)
        # The operator re-publishes a whole day at once (all slots recreated),
        # so the newest updated_at of any slot is the schedule's revision time.
        revision: datetime | None = None
        for schedule in schedules:
            for slot in schedule.get("series", []):
                stamp = _parse_utc(slot.get("updated_at") or slot.get("created_at"))
                if stamp is not None and (revision is None or stamp > revision):
                    revision = stamp
        for schedule in schedules:
            from_str = schedule.get("from", "")
            try:
                from_utc = datetime.fromisoformat(from_str.replace("Z", "+00:00"))
            except (ValueError, AttributeError):
                _LOGGER.warning("energy_mk: cannot parse schedule from=%r", from_str)
                continue
            for slot in schedule.get("series", []):
                if slot.get("outage_queue_id") != self.queue_id:
                    continue
                slot_type = slot.get("type", "OFF")
                if slot_type not in KNOWN_TYPES:
                    if slot_type not in self._unknown_types_logged:
                        self._unknown_types_logged.add(slot_type)
                        _LOGGER.warning(
                            "energy_mk: unknown slot type %r, treating as OFF",
                            slot_type,
                        )
                    slot_type = "OFF"
                slot_dt = from_utc + timedelta(
                    minutes=(slot["time_series_id"] - 1) * SLOT_MINUTES
                )
                existing = slot_map.get(slot_dt)
                if existing is None or existing == "PROBABLY_OFF":
                    slot_map[slot_dt] = slot_type
                elif existing != slot_type:
                    # Deliberate: OFF wins over a conflicting duplicate. Logged so
                    # that real-world schedule revisions (e.g. an outage cancelled
                    # to ON in a later schedule) become visible and the merge rule
                    # can be revisited with actual API evidence.
                    _LOGGER.debug(
                        "energy_mk: conflicting slot %s: keeping %s, ignoring %s",
                        slot_dt,
                        existing,
                        slot_type,
                    )
        await self._async_track_revision(slot_map, schedule_ids, revision)
        return slot_map

    async def _async_track_revision(
        self,
        slot_map: dict[datetime, str],
        schedule_ids: list[str],
        revision: datetime | None,
    ) -> None:
        """Diff against the stored version, fire schedule_changed, store the new one.

        Only the rest of the same schedule (same ids, from the current slot on)
        is compared: a new day is not a change, and edits to past slots don't
        matter. No event on the very first fetch (nothing to compare with).
        """
        prev = self._stored
        if prev and prev.get("schedule_ids") == schedule_ids:
            now_slot = floor_to_slot(dt_util.utcnow())
            old_map = self._stored_slot_map()
            old_rest = {dt: t for dt, t in old_map.items() if dt >= now_slot}
            new_rest = {dt: t for dt, t in slot_map.items() if dt >= now_slot}
            if old_rest != new_rest:
                old_windows = slot_windows(old_map, now_slot)
                new_windows = slot_windows(slot_map, now_slot)
                _LOGGER.info(
                    "energy_mk: queue %s schedule changed: %s -> %s",
                    self.queue_id,
                    old_windows,
                    new_windows,
                )
                self.hass.bus.async_fire(
                    EVENT_SCHEDULE_CHANGED,
                    {
                        "queue": self.queue_id,
                        "old": old_windows,
                        "new": new_windows,
                        "revision_at": dt_util.as_local(revision).isoformat()
                        if revision
                        else None,
                    },
                )
        new = {
            "schedule_ids": schedule_ids,
            "revision": revision.isoformat() if revision else None,
            "slots": {dt.isoformat(): t for dt, t in sorted(slot_map.items())},
        }
        if new != prev:
            self._stored = new
            await self._store.async_save(new)
        self.revision_at = revision

    def current_state(self) -> str:
        """Return the power state of the current 30-min slot (ON when no data)."""
        slot_map = self.data or {}
        return slot_map.get(floor_to_slot(dt_util.utcnow()), "ON")

    @callback
    def async_handle_data_updated(self) -> None:
        """Re-evaluate state, fire events, and (re)arm timers.

        Runs after every successful refresh and at every slot boundary
        (registered as a coordinator listener in __init__.py).
        """
        self._async_evaluate_events()
        self._async_schedule_warnings()
        self._async_schedule_boundary_tick()

    @callback
    def _async_evaluate_events(self) -> None:
        new_state = self.current_state()
        if self._previous_state is not None and new_state != self._previous_state:
            if new_state in OUTAGE_TYPES:
                slot_map = self.data or {}
                restoration = outage_block_end(
                    slot_map, floor_to_slot(dt_util.utcnow())
                )
                self.hass.bus.async_fire(
                    EVENT_OUTAGE_STARTED,
                    {
                        "queue": self.queue_id,
                        "state": new_state,
                        "restoration_at": dt_util.as_local(restoration).isoformat(),
                    },
                )
            elif new_state == "ON":
                self.hass.bus.async_fire(
                    EVENT_POWER_RESTORED,
                    {"queue": self.queue_id},
                )
        self._previous_state = new_state

    @callback
    def _async_schedule_warnings(self) -> None:
        self._cancel_warnings()
        slot_map = self.data or {}
        next_outage = next_block_start(slot_map, dt_util.utcnow(), OUTAGE_TYPES)
        if next_outage is None:
            return
        outage_type = slot_map[next_outage]
        outage_at_local = dt_util.as_local(next_outage).isoformat()
        now_utc = dt_util.utcnow()
        intervals = entry_option(
            self.config_entry, CONF_WARNING_INTERVALS, DEFAULT_WARNING_INTERVALS
        )
        for minutes in intervals:
            fire_at = next_outage - timedelta(minutes=minutes)
            if fire_at > now_utc:
                self._warning_unsubs.append(
                    async_track_point_in_time(
                        self.hass,
                        self._make_warning_callback(
                            {
                                "queue": self.queue_id,
                                "minutes_before": minutes,
                                "type": outage_type,
                                "outage_at": outage_at_local,
                            }
                        ),
                        fire_at,
                    )
                )

    def _make_warning_callback(self, payload: dict):
        # Must be a @callback: a plain lambda is run by HA in an executor
        # thread, where hass.bus.async_fire is not allowed.
        @callback
        def _fire(_now: datetime) -> None:
            self.hass.bus.async_fire(EVENT_OUTAGE_WARNING, payload)

        return _fire

    @callback
    def _async_schedule_boundary_tick(self) -> None:
        if self._boundary_unsub is not None:
            self._boundary_unsub()
            self._boundary_unsub = None
        slot_map = self.data or {}
        now_utc = dt_util.utcnow()
        # Nothing changes at slot boundaries once the schedule is exhausted.
        if not slot_map or max(slot_map) + timedelta(minutes=SLOT_MINUTES) <= now_utc:
            return
        next_boundary = floor_to_slot(now_utc) + timedelta(minutes=SLOT_MINUTES)
        self._boundary_unsub = async_track_point_in_time(
            self.hass, self._async_handle_boundary, next_boundary
        )

    @callback
    def _async_handle_boundary(self, _now: datetime) -> None:
        self._boundary_unsub = None
        # Re-renders the entities and re-enters async_handle_data_updated
        # via the coordinator listeners.
        self.async_update_listeners()

    def _cancel_warnings(self) -> None:
        for unsub in self._warning_unsubs:
            unsub()
        self._warning_unsubs.clear()

    async def async_shutdown(self) -> None:
        """Cancel all timers when the config entry is unloaded."""
        self._cancel_warnings()
        if self._boundary_unsub is not None:
            self._boundary_unsub()
            self._boundary_unsub = None
        await super().async_shutdown()
