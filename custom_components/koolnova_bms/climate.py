""" for Climate integration. """
from __future__ import annotations
import logging

from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.components.climate import (
    ClimateEntity,
)
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
)
from homeassistant.helpers.event import async_call_later
import time

from homeassistant.components.climate.const import (
    HVACMode,
    FAN_OFF,
)

from .const import (
    DOMAIN,
    SUPPORT_FLAGS,
    SUPPORTED_FAN_MODES,
    FAN_TRANSLATION,
)

from .coordinator import KoolnovaCoordinator

from homeassistant.const import (
    UnitOfTemperature,
)

from .koolnova.device import Koolnova, Area
from .koolnova.const import (
    MIN_TEMP_ORDER,
    MAX_TEMP_ORDER,
    STEP_TEMP_ORDER,
    ZoneState,
    ZoneFanMode,
    GlobalMode,
)

_LOGGER = logging.getLogger(__name__)

# The Koolnova controller applies a written value a few seconds after the
# Modbus write is acknowledged. Reading back immediately returns the old value,
# which made the UI bounce back until the next poll. After a write we keep the
# requested value (optimistic state) and confirm it with a delayed refresh.
REFRESH_DELAY = 8  # seconds before reading back after a write
PENDING_HOLD = 25  # max seconds to keep a value the controller has not confirmed yet

async def async_setup_entry(hass: HomeAssistant,
                            entry: ConfigEntry,
                            async_add_entities: AddEntitiesCallback
                            ) -> None:
    """Setup switch entries"""

    entities = []
    runtime_data = hass.data[DOMAIN][entry.entry_id]
    coordinator = runtime_data["coordinator"]
    device = runtime_data["device"]

    for area in device.areas:
        entities.append(AreaClimateEntity(coordinator, device, area))
    async_add_entities(entities)

class AreaClimateEntity(CoordinatorEntity, ClimateEntity):
    """ Reperesentation of a climate entity """
    # pylint: disable = too-many-instance-attributes

    _attr_supported_features: int = SUPPORT_FLAGS
    _attr_temperature_unit: str = UnitOfTemperature.CELSIUS
    _attr_hvac_modes: list[HVACMode] = [HVACMode.OFF]
    _attr_fan_modes: list[str] = SUPPORTED_FAN_MODES
    _attr_hvac_mode: HVACMode = HVACMode.OFF
    _attr_fan_mode: str = FAN_OFF
    _attr_min_temp: float = MIN_TEMP_ORDER
    _attr_max_temp: float = MAX_TEMP_ORDER
    _attr_precision: float = STEP_TEMP_ORDER
    _attr_target_temperature_high: float = MAX_TEMP_ORDER
    _attr_target_temperature_low: float = MIN_TEMP_ORDER
    _attr_target_temperature_step: float = STEP_TEMP_ORDER
    _enable_turn_on_off_backwards_compatibility: bool = False

    def __init__(self,
                coordinator: KoolnovaCoordinator, # pylint: disable=unused-argument
                device: Koolnova, # pylint: disable=unused-argument
                area: Area, # pylint: disable=unused-argument
                ) -> None:
        """ Class constructor """
        super().__init__(coordinator)
        self._device = device
        self._area = area
        self._attr_name = f"{self._device.name} {self._area.name}"
        self._attr_device_info = self._device.device_info
        self._attr_unique_id = f"{DOMAIN}-{self._device.name}-{self._area.name}-area-climate"
        self._attr_current_temperature = self._area.real_temp
        self._attr_target_temperature = self._area.order_temp
        self._attr_fan_mode = FAN_TRANSLATION[int(self._area.fan_mode)]
        self._pending: dict[str, tuple[object, float]] = {}
        self._unsub_refresh = None
        self._sync_hvac_mode_attrs()

    def _set_pending(self, field: str, value) -> None:
        """Remember a written value until the controller confirms it."""
        self._pending[field] = (value, time.monotonic() + PENDING_HOLD)

    def _pending_value(self, field: str, polled):
        """Return the value to expose for a field, given the polled value."""
        if field not in self._pending:
            return polled
        value, deadline = self._pending[field]
        if polled == value or time.monotonic() > deadline:
            del self._pending[field]
            return polled
        return value

    def _schedule_refresh(self) -> None:
        """Publish the optimistic state now and read back after a short delay."""
        self.async_write_ha_state()
        if self._unsub_refresh:
            self._unsub_refresh()

        async def _refresh(_now) -> None:
            self._unsub_refresh = None
            await self.coordinator.async_request_refresh()

        self._unsub_refresh = async_call_later(self.hass, REFRESH_DELAY, _refresh)

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a pending delayed refresh."""
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None
        await super().async_will_remove_from_hass()

    @staticmethod
    def _global_mode_to_hvac_mode(global_mode: GlobalMode) -> HVACMode | None:
        """Translate the controller-wide Koolnova mode to a Home Assistant HVAC mode."""
        global_hvac_modes = {
            int(GlobalMode.VENTILATION): HVACMode.FAN_ONLY,
            int(GlobalMode.COLD): HVACMode.COOL,
            int(GlobalMode.HEAT): HVACMode.HEAT,
            int(GlobalMode.DEHUMIDIFICATION): HVACMode.DRY,
            int(GlobalMode.HEATING_FLOOR): HVACMode.HEAT,
            int(GlobalMode.REFRESHING_FLOOR): HVACMode.COOL,
            int(GlobalMode.HEATING_FLOOR_2): HVACMode.HEAT,
        }
        return global_hvac_modes.get(int(global_mode))

    def _current_global_hvac_mode(self) -> HVACMode | None:
        """Return the current controller-wide HVAC mode from the latest snapshot."""
        coordinator_data = self.coordinator.data or {}
        return self._global_mode_to_hvac_mode(
            coordinator_data.get("glob", self._device.global_mode)
        )

    def _translate_to_hvac_mode(self) -> HVACMode:
        """Translate the zone state to HA while keeping heat/cool controller-wide."""
        if self._area.state == ZoneState.STATE_OFF:
            return HVACMode.OFF

        return self._current_global_hvac_mode() or HVACMode.OFF

    def _sync_hvac_mode_attrs(self) -> None:
        """Refresh the advertised HVAC modes and the current mode together."""
        global_hvac_mode = self._current_global_hvac_mode()
        self._attr_hvac_modes = (
            [HVACMode.OFF, global_hvac_mode]
            if global_hvac_mode is not None
            else [HVACMode.OFF]
        )
        self._attr_hvac_mode = self._translate_to_hvac_mode()

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """Return only off plus the current global HVAC mode for zone entities."""
        return self._attr_hvac_modes

    async def async_set_temperature(self,
                                    **kwargs,
                                    ) -> None:
        """ set new target temperature """
        _LOGGER.debug("[Climate {}] set target temp - kwargs: {}".format(self._area.id_zone, kwargs))
        if "temperature" in kwargs:
            target_temp = kwargs.get("temperature")
            ret = await self._device.async_set_area_target_temp(zone_id = self._area.id_zone, temp = target_temp)
            if not ret:
                _LOGGER.error("Error sending target temperature for area id {}".format(self._area.id_zone))
            else:
                self._set_pending("order_temp", float(target_temp))
                self._attr_target_temperature = float(target_temp)
        else:
            _LOGGER.warning("Target temperature not defined for climate id {}".format(self._area.id_zone))
        self._schedule_refresh()

    async def async_set_fan_mode(self,
                                    fan_mode:str,
                                    ) -> None:
        """ set new target fan mode """
        _LOGGER.debug("[Climate {}] set new fan mode: {}".format(self._area.id_zone, fan_mode))
        for k,v in FAN_TRANSLATION.items():
            if v == fan_mode:
                opt = k
                break
        ret = await self._device.async_set_area_fan_mode(zone_id = self._area.id_zone,
                                                            mode = ZoneFanMode(opt))
        if not ret:
            _LOGGER.error("Error setting new fan value for area id {}".format(self._area.id_zone))
        else:
            self._set_pending("fan_mode", ZoneFanMode(opt))
            self._attr_fan_mode = fan_mode
        self._schedule_refresh()

    async def async_set_hvac_mode(self,
                                    hvac_mode:HVACMode,
                                    ) -> None:
        """Set the zone on/off state without changing the controller-wide HVAC mode."""
        _LOGGER.debug("[Climate {}] set new hvac mode: {}".format(self._area.id_zone, hvac_mode))
        if hvac_mode == HVACMode.OFF:
            await self._async_set_zone_state(ZoneState.STATE_OFF)
            return

        global_hvac_mode = self._current_global_hvac_mode()
        if hvac_mode != global_hvac_mode:
            raise ValueError(
                "Area HVAC mode cannot change the controller-wide Koolnova mode; "
                "use the Global HVAC mode select entity"
            )

        await self._async_set_zone_state(ZoneState.STATE_ON)

    async def _async_set_zone_state(self, state: ZoneState) -> None:
        """Write the zone on/off state and expose it optimistically."""
        if state == ZoneState.STATE_OFF:
            ret = await self._device.async_set_area_off(zone_id = self._area.id_zone)
        else:
            ret = await self._device.async_set_area_on(zone_id = self._area.id_zone)
        if not ret:
            _LOGGER.error("Error setting HVAC state {} for area id {}".format(state, self._area.id_zone))
        else:
            self._set_pending("state", state)
            self._area.state = state
            self._sync_hvac_mode_attrs()
        self._schedule_refresh()

    async def async_turn_off(self) -> None:
        """Turn the entity off."""
        _LOGGER.debug("[Climate {}] turn off".format(self._area.id_zone))
        await self._async_set_zone_state(ZoneState.STATE_OFF)

    async def async_turn_on(self) -> None:
        """Turn the entity on."""
        _LOGGER.debug("[Climate {}] turn on".format(self._area.id_zone))
        await self._async_set_zone_state(ZoneState.STATE_ON)

    @callback
    def _handle_coordinator_update(self) -> None:
        """ Handle updated data from the coordinator """
        coordinator_data = self.coordinator.data or {}
        for _cur_area in coordinator_data.get('areas', []):
            if _cur_area.id_zone == self._area.id_zone:
                _LOGGER.debug("[UPDATE] [Climate {}] temp:{} - target:{} - state: {} - hvac:{} - fan:{}".format(_cur_area.id_zone,
                                                                                                        _cur_area.real_temp,
                                                                                                        _cur_area.order_temp,
                                                                                                        _cur_area.state,
                                                                                                        _cur_area.clim_mode,
                                                                                                        _cur_area.fan_mode))
                # Keep values written recently until the controller reports them.
                _cur_area.state = self._pending_value("state", _cur_area.state)
                _cur_area.order_temp = self._pending_value("order_temp", _cur_area.order_temp)
                _cur_area.fan_mode = self._pending_value("fan_mode", _cur_area.fan_mode)
                self._area = _cur_area
                self._attr_current_temperature = _cur_area.real_temp
                self._attr_target_temperature = _cur_area.order_temp
                self._sync_hvac_mode_attrs()
                self._attr_fan_mode = FAN_TRANSLATION[int(_cur_area.fan_mode)]
        self.async_write_ha_state()
