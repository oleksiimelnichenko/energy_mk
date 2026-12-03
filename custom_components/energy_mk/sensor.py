"""Mykolaiv region power outage schedule sensors."""
from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from . import EnergyMkConfigEntry
from .const import DOMAIN, QUEUE_NAMES
from .coordinator import (
    CONFIRMED_OUTAGE_TYPES,
    OUTAGE_TYPES,
    EnergyMkCoordinator,
    floor_to_slot,
    next_block_start,
    outage_block_end,
    slot_windows,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EnergyMkConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            EnergyMkStatusSensor(coordinator),
            EnergyMkNextOutageSensor(coordinator),
            EnergyMkNextRestorationSensor(coordinator),
            EnergyMkNextProbableOutageSensor(coordinator),
        ]
    )


class EnergyMkEntity(CoordinatorEntity[EnergyMkCoordinator], SensorEntity):
    """Base entity: shared unique_id scheme, naming, and device grouping."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: EnergyMkCoordinator, key: str) -> None:
        super().__init__(coordinator)
        queue_name = QUEUE_NAMES.get(coordinator.queue_id, str(coordinator.queue_id))
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"queue_{coordinator.queue_id}")},
            name=f"Energy MK {queue_name}",
            manufacturer="Mykolaivoblenergo",
            model=f"Queue {queue_name}",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://off.energy.mk.ua/",
        )


class EnergyMkStatusSensor(EnergyMkEntity):
    """Current 30-min slot power status."""

    _attr_icon = "mdi:transmission-tower"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = ["ON", "OFF", "SURE_OFF", "PROBABLY_OFF"]

    def __init__(self, coordinator: EnergyMkCoordinator) -> None:
        super().__init__(coordinator, "status")

    @property
    def native_value(self) -> str:
        return self.coordinator.current_state()

    @property
    def extra_state_attributes(self) -> dict:
        revision = self.coordinator.revision_at
        return {
            "schedule": slot_windows(self.coordinator.data or {}),
            "queue": self.coordinator.queue_id,
            "schedule_updated_at": dt_util.as_local(revision).isoformat()
            if revision
            else None,
        }


class EnergyMkNextOutageSensor(EnergyMkEntity):
    """Start of the next confirmed (OFF/SURE_OFF) outage block.

    A block already in progress is skipped: during an outage this shows the
    following outage, not the next slot of the current one.
    """

    _attr_icon = "mdi:clock-alert-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: EnergyMkCoordinator) -> None:
        super().__init__(coordinator, "next_outage")

    @property
    def native_value(self) -> datetime | None:
        slot_map: dict[datetime, str] = self.coordinator.data or {}
        return next_block_start(slot_map, dt_util.utcnow(), CONFIRMED_OUTAGE_TYPES)


class EnergyMkNextRestorationSensor(EnergyMkEntity):
    """Time when power returns: end of the current outage, else of the next one."""

    _attr_icon = "mdi:clock-check-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: EnergyMkCoordinator) -> None:
        super().__init__(coordinator, "next_restoration")

    @property
    def native_value(self) -> datetime | None:
        slot_map: dict[datetime, str] = self.coordinator.data or {}
        now_utc = dt_util.utcnow()
        current_slot = floor_to_slot(now_utc)
        if slot_map.get(current_slot) in CONFIRMED_OUTAGE_TYPES:
            return outage_block_end(slot_map, current_slot)
        next_outage = next_block_start(slot_map, now_utc, CONFIRMED_OUTAGE_TYPES)
        if next_outage is None:
            return None
        return outage_block_end(slot_map, next_outage)


class EnergyMkNextProbableOutageSensor(EnergyMkEntity):
    """Start of the next possible (PROBABLY_OFF) block that follows power.

    A PROBABLY_OFF run right after an OFF/SURE_OFF slot only extends that
    outage (and is already counted in next_restoration), so it is skipped:
    otherwise during an outage this read "possible outage in 1 h" while the
    power was already off.
    """

    _attr_icon = "mdi:clock-question-outline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: EnergyMkCoordinator) -> None:
        super().__init__(coordinator, "next_probable_outage")

    @property
    def native_value(self) -> datetime | None:
        slot_map: dict[datetime, str] = self.coordinator.data or {}
        return next_block_start(
            slot_map, dt_util.utcnow(), ("PROBABLY_OFF",), OUTAGE_TYPES
        )
