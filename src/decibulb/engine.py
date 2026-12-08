"""Turn control events into device commands.

Classes:
    Engine: Applies the user's config to each ControlEvent.

Functions:
    apply_curve: Map a fader position to a brightness level.
    hue_to_rgb: Convert a 0.0 to 1.0 hue to a fully saturated RGB color.
    level_to_kelvin: Convert a 0.0 to 1.0 level to a color temperature.
"""

import asyncio
import colorsys
import logging

from decibulb.config import Action, ControlMapping, Curve
from decibulb.devices.base import Capability
from decibulb.events import ControlEvent, ControlKind
from decibulb.throttle import DeviceQueue

logger = logging.getLogger(__name__)

WARMEST_KELVIN = 2700
COOLEST_KELVIN = 6500
PERCEPTUAL_EXPONENT = 2.0  # eyes see brightness roughly as the square of light output
# A healthy power read takes about 0.1 s. Past this, toggle from the last known state.
POWER_READ_TIMEOUT = 2.0
# How long a toggle waits for its commands to go out before the next press is handled.
TOGGLE_SEND_TIMEOUT = 2.0


def apply_curve(position: float, curve: Curve) -> float:
    """Map a fader position to a brightness level.

    Args:
        position: Fader position from 0.0 to 1.0.
        curve: PERCEPTUAL gives finer control at the dim end, where eyes
            notice small changes most. LINEAR returns the position as is.

    Returns:
        Brightness from 0.0 to 1.0.
    """
    if curve is Curve.LINEAR:
        return position
    return position**PERCEPTUAL_EXPONENT


def hue_to_rgb(hue: float) -> tuple[int, int, int]:
    """Convert a 0.0 to 1.0 hue to a fully saturated RGB color.

    Args:
        hue: Position around the color wheel. 0.0 and 1.0 are both red.

    Returns:
        Red, green, and blue, each from 0 to 255.
    """
    red, green, blue = colorsys.hsv_to_rgb(hue, 1.0, 1.0)
    return round(red * 255), round(green * 255), round(blue * 255)


def level_to_kelvin(level: float) -> int:
    """Convert a 0.0 to 1.0 level to a color temperature.

    Args:
        level: 0.0 for the warmest white, 1.0 for the coolest.

    Returns:
        Color temperature in kelvin.
    """
    return round(WARMEST_KELVIN + level * (COOLEST_KELVIN - WARMEST_KELVIN))


class Engine:
    """Applies the user's config to each ControlEvent.

    The engine remembers each device's fader level and power state, so the
    master fader can scale every light and buttons can toggle. Devices
    without a queue, such as ones that failed to connect, are skipped.

    Attributes:
        master: Current master brightness, from 0.0 to 1.0.
    """

    def __init__(
        self,
        controls: dict[str, ControlMapping],
        queues: dict[str, DeviceQueue],
        curve: Curve = Curve.PERCEPTUAL,
        power: dict[str, bool] | None = None,
    ) -> None:
        """Create an engine.

        Args:
            controls: Control mappings from the config, by control name.
            queues: A running DeviceQueue for each connected device, by name.
            curve: How fader position maps to brightness.
            power: Each device's power state at startup, by name. Devices
                left out are assumed to be on.
        """
        self._controls = controls
        self._queues = queues
        self._curve = curve
        self.master = 1.0
        self._levels = {name: 1.0 for name in queues}
        power = power or {}
        self._power = {name: power.get(name, True) for name in queues}
        self._toggles: set[asyncio.Task] = set()
        self._toggle_lock = asyncio.Lock()  # one toggle at a time, in press order

    def add_device(self, name: str, queue: DeviceQueue, on: bool = True) -> None:
        """Start controlling a device, or resume one that reconnected.

        Args:
            name: The device's name from the config.
            queue: A running DeviceQueue for the device.
            on: Whether the device is on right now.
        """
        self._queues[name] = queue
        self._levels.setdefault(name, 1.0)  # keep the fader level from before a reconnect
        self._power[name] = on

    def remove_device(self, name: str) -> None:
        """Stop controlling a device, such as one that disconnected.

        Args:
            name: The device's name from the config.
        """
        self._queues.pop(name, None)

    def handle(self, event: ControlEvent) -> None:
        """Apply one event.

        Events for unmapped controls, and events from the wrong kind of
        control (such as a button mapped to brightness), are ignored.

        Args:
            event: The event from the board.
        """
        mapping = self._controls.get(event.control)
        if mapping is None:
            return

        names = [name for name in mapping.devices if name in self._queues]

        if mapping.action is Action.TOGGLE_POWER:
            if event.kind is ControlKind.BUTTON and event.pressed and names:
                # Reading the lights takes a moment, so toggle in the background
                # instead of holding up the faders.
                task = asyncio.create_task(self._toggle(names))
                self._toggles.add(task)
                task.add_done_callback(self._toggles.discard)
            return

        if event.kind is not ControlKind.FADER:
            logger.debug("%s: %s needs a fader", event.control, mapping.action.value)
            return

        match mapping.action:
            case Action.MASTER_BRIGHTNESS:
                self._set_master(event.value)
            case Action.BRIGHTNESS:
                for name in names:
                    self._set_level(name, event.value)
            case Action.COLOR:
                for name in names:
                    self._submit(name, Capability.COLOR, hue_to_rgb(event.value))
            case Action.COLOR_TEMP:
                for name in names:
                    self._submit(name, Capability.COLOR_TEMP, level_to_kelvin(event.value))

    def _set_level(self, name: str, level: float) -> None:
        """Set one device's fader level, turning it on if it was off."""
        self._levels[name] = level
        if not self._power[name]:
            self._power[name] = True
            self._submit(name, Capability.POWER, True)
        self._submit(name, Capability.BRIGHTNESS, self._brightness(name))

    def _set_master(self, master: float) -> None:
        """Rescale every connected light that's on."""
        self.master = master
        for name in self._queues:
            if self._power[name]:
                self._submit(name, Capability.BRIGHTNESS, self._brightness(name))

    def _brightness(self, name: str) -> float:
        """Return a device's brightness from its fader level and the master."""
        return apply_curve(self._levels[name] * self.master, self._curve)

    async def wait_toggles(self) -> None:
        """Wait until every button press so far has been handled."""
        while self._toggles:
            await asyncio.gather(*self._toggles, return_exceptions=True)

    async def _toggle(self, names: list[str]) -> None:
        """Turn the devices off if any are on, otherwise turn them all on.

        Reads each light's real power state first, since Alexa or the Govee
        app may have changed it since decibulb last did.
        """
        async with self._toggle_lock:
            await self._refresh_power(names)
            names = [name for name in names if name in self._queues]
            if not names:
                return
            turn_on = not any(self._power[name] for name in names)
            for name in names:
                self._power[name] = turn_on
                self._submit(name, Capability.POWER, turn_on)
            # Let the commands go out before the next press reads the lights,
            # so a quick double press doesn't read the old state.
            idle = [self._queues[name].wait_idle() for name in names]
            try:
                await asyncio.wait_for(asyncio.gather(*idle), TOGGLE_SEND_TIMEOUT)
            except TimeoutError:
                logger.warning("Power commands for %s are taking a while", ", ".join(names))

    async def _refresh_power(self, names: list[str]) -> None:
        """Update the remembered power state of each device from the device itself."""
        states = await asyncio.gather(*(self._read_power(name) for name in names))
        for name, on in zip(names, states):
            queue = self._queues.get(name)
            if queue is None:  # disconnected while reading
                continue
            if on is not None and on != self._power[name]:
                logger.debug("%s was turned %s outside decibulb", name, "on" if on else "off")
                self._power[name] = on
            # Unknown (None) makes the queue send the next power command no matter what.
            queue.record_state(Capability.POWER, on)

    async def _read_power(self, name: str) -> bool | None:
        """Ask a device whether it's on. None if it can't tell or doesn't answer in time."""
        device = self._queues[name].device
        try:
            return await asyncio.wait_for(device.read_power(), POWER_READ_TIMEOUT)
        except (ConnectionError, TimeoutError) as err:
            logger.warning("Couldn't read whether %s is on, using last known state: %s", name, err)
            return None

    def _submit(self, name: str, capability: Capability, value: object) -> None:
        """Queue a command if the device supports it."""
        queue = self._queues[name]
        if queue.device.supports(capability):
            queue.submit(capability, value)