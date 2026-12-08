"""Tests for decibulb.engine."""

import asyncio

import pytest

from decibulb.config import Action, ControlMapping, Curve
from decibulb.devices.base import Capability
from decibulb.devices.fake import FakeDevice
from decibulb.engine import Engine, apply_curve, hue_to_rgb, level_to_kelvin
from decibulb.events import ControlEvent, ControlKind


class RecordingQueue:
    """Stands in for DeviceQueue and records every submitted command.

    Power commands also change the fake device, so reading it back works.
    """

    def __init__(self, device):
        self.device = device
        self.sent = []
        self.recorded = []

    def submit(self, capability, value):
        self.sent.append((capability, value))
        if capability is Capability.POWER:
            self.device.on = value

    def record_state(self, capability, value):
        self.recorded.append((capability, value))

    async def wait_idle(self):
        pass


class SlowPowerDevice(FakeDevice):
    async def read_power(self):
        await asyncio.sleep(10)


class UnreadableDevice(FakeDevice):
    async def read_power(self):
        raise ConnectionError("no reply")


class PowerOnlyDevice(FakeDevice):
    capabilities = frozenset({Capability.POWER})


CONTROLS = {
    "fader.1": ControlMapping("fader.1", Action.BRIGHTNESS, ("desk",)),
    "fader.2": ControlMapping("fader.2", Action.BRIGHTNESS, ("corner",)),
    "fader.5": ControlMapping("fader.5", Action.COLOR, ("desk", "corner")),
    "fader.6": ControlMapping("fader.6", Action.COLOR_TEMP, ("desk",)),
    "master": ControlMapping("master", Action.MASTER_BRIGHTNESS),
    "solo.1": ControlMapping("solo.1", Action.TOGGLE_POWER, ("desk",)),
    "solo.8": ControlMapping("solo.8", Action.TOGGLE_POWER, ("desk", "corner")),
    "f1": ControlMapping("f1", Action.BRIGHTNESS, ("desk",)),
    "fader.8": ControlMapping("fader.8", Action.TOGGLE_POWER, ("plug",)),
}


@pytest.fixture
def setup():
    queues = {
        "desk": RecordingQueue(FakeDevice("desk")),
        "corner": RecordingQueue(FakeDevice("corner")),
        "plug": RecordingQueue(PowerOnlyDevice("plug")),
    }
    return Engine(CONTROLS, queues, Curve.LINEAR), queues


def fader(name, value):
    return ControlEvent(name, ControlKind.FADER, value)


def press(name):
    return ControlEvent(name, ControlKind.BUTTON, 1.0)


def release(name):
    return ControlEvent(name, ControlKind.BUTTON, 0.0)


def play(engine, *events, wait_each=True):
    """Handle events inside an event loop, since button presses run as tasks."""

    async def main():
        for event in events:
            engine.handle(event)
            if wait_each:
                await engine.wait_toggles()
        await engine.wait_toggles()

    asyncio.run(main())


B, P = Capability.BRIGHTNESS, Capability.POWER


@pytest.mark.parametrize(
    ("hue", "rgb"),
    [(0.0, (255, 0, 0)), (1 / 3, (0, 255, 0)), (2 / 3, (0, 0, 255)), (1.0, (255, 0, 0))],
)
def test_hue_to_rgb(hue, rgb):
    assert hue_to_rgb(hue) == rgb


@pytest.mark.parametrize(("level", "kelvin"), [(0.0, 2700), (0.5, 4600), (1.0, 6500)])
def test_level_to_kelvin(level, kelvin):
    assert level_to_kelvin(level) == kelvin


def test_fader_sets_brightness(setup):
    engine, queues = setup
    engine.handle(fader("fader.1", 0.62))
    assert queues["desk"].sent == [(B, 0.62)]
    assert queues["corner"].sent == []


def test_master_scales_faders(setup):
    engine, queues = setup
    engine.handle(fader("master", 0.5))
    engine.handle(fader("fader.1", 0.8))
    assert queues["desk"].sent[-1] == (B, pytest.approx(0.4))


def test_master_updates_every_light_that_is_on(setup):
    engine, queues = setup
    play(engine, fader("fader.1", 0.8), fader("fader.2", 0.6), press("solo.1"))
    for queue in queues.values():
        queue.sent.clear()

    engine.handle(fader("master", 0.5))
    assert queues["desk"].sent == []
    assert queues["corner"].sent == [(B, pytest.approx(0.3))]


def test_button_toggles_on_press_only(setup):
    engine, queues = setup
    play(engine, press("solo.1"), release("solo.1"), press("solo.1"))
    assert queues["desk"].sent == [(P, False), (P, True)]


def test_group_toggle_turns_all_off_if_any_are_on(setup):
    engine, queues = setup
    play(engine, press("solo.1"), press("solo.8"))
    assert queues["desk"].sent[-1] == (P, False)
    assert queues["corner"].sent == [(P, False)]
    play(engine, press("solo.8"))
    assert queues["desk"].sent[-1] == (P, True)
    assert queues["corner"].sent[-1] == (P, True)


def test_moving_a_fader_turns_its_light_back_on(setup):
    engine, queues = setup
    play(engine, press("solo.1"), fader("fader.1", 0.5))
    assert queues["desk"].sent == [(P, False), (P, True), (B, 0.5)]


def test_toggle_uses_the_lights_real_state(setup):
    engine, queues = setup
    queues["desk"].device.on = False  # turned off by Alexa; the engine still thinks it's on
    play(engine, press("solo.1"))
    assert queues["desk"].sent == [(P, True)]
    assert queues["desk"].recorded == [(P, False)]


def test_group_toggle_uses_the_lights_real_state(setup):
    engine, queues = setup
    queues["desk"].device.on = False
    queues["corner"].device.on = False
    play(engine, press("solo.8"))
    assert queues["desk"].sent == [(P, True)]
    assert queues["corner"].sent == [(P, True)]


def test_quick_presses_are_handled_in_order(setup):
    engine, queues = setup
    play(engine, press("solo.1"), press("solo.1"), press("solo.1"), wait_each=False)
    assert queues["desk"].sent == [(P, False), (P, True), (P, False)]


def test_toggle_falls_back_to_last_known_state_when_unreadable():
    controls = {"solo.1": ControlMapping("solo.1", Action.TOGGLE_POWER, ("desk",))}
    desk = RecordingQueue(UnreadableDevice("desk"))
    engine = Engine(controls, {"desk": desk}, Curve.LINEAR, power={"desk": False})
    play(engine, press("solo.1"))
    assert desk.sent == [(P, True)]
    # Unknown state, so the queue must not skip the command.
    assert desk.recorded == [(P, None)]


def test_toggle_doesnt_wait_forever_for_a_slow_read(monkeypatch):
    monkeypatch.setattr("decibulb.engine.POWER_READ_TIMEOUT", 0.01)
    controls = {"solo.1": ControlMapping("solo.1", Action.TOGGLE_POWER, ("desk",))}
    desk = RecordingQueue(SlowPowerDevice("desk"))
    engine = Engine(controls, {"desk": desk}, Curve.LINEAR)
    play(engine, press("solo.1"))
    assert desk.sent == [(P, False)]


def test_color_fader(setup):
    engine, queues = setup
    engine.handle(fader("fader.5", 0.0))
    assert queues["desk"].sent == [(Capability.COLOR, (255, 0, 0))]
    assert queues["corner"].sent == [(Capability.COLOR, (255, 0, 0))]


def test_color_temp_fader(setup):
    engine, queues = setup
    engine.handle(fader("fader.6", 1.0))
    assert queues["desk"].sent == [(Capability.COLOR_TEMP, 6500)]


def test_unmapped_controls_are_ignored(setup):
    engine, queues = setup
    engine.handle(fader("fader.7", 0.5))
    assert all(queue.sent == [] for queue in queues.values())


def test_wrong_kind_of_control_is_ignored(setup):
    engine, queues = setup
    engine.handle(press("f1"))
    engine.handle(fader("fader.8", 1.0))
    assert all(queue.sent == [] for queue in queues.values())


def test_unsupported_commands_are_skipped(setup):
    engine, queues = setup
    engine.handle(fader("master", 0.5))
    assert queues["plug"].sent == []


def test_devices_without_a_queue_are_skipped():
    controls = {"fader.1": ControlMapping("fader.1", Action.BRIGHTNESS, ("desk", "gone"))}
    desk = RecordingQueue(FakeDevice("desk"))
    engine = Engine(controls, {"desk": desk}, Curve.LINEAR)
    engine.handle(fader("fader.1", 0.5))
    assert desk.sent == [(B, 0.5)]


@pytest.mark.parametrize(
    ("position", "perceptual"),
    [(0.0, 0.0), (0.1, 0.01), (0.5, 0.25), (0.8, 0.64), (1.0, 1.0)],
)
def test_apply_curve(position, perceptual):
    assert apply_curve(position, Curve.PERCEPTUAL) == pytest.approx(perceptual)
    assert apply_curve(position, Curve.LINEAR) == position


def test_perceptual_curve_applies_to_fader_and_master():
    controls = {
        "fader.1": ControlMapping("fader.1", Action.BRIGHTNESS, ("desk",)),
        "master": ControlMapping("master", Action.MASTER_BRIGHTNESS),
    }
    desk = RecordingQueue(FakeDevice("desk"))
    engine = Engine(controls, {"desk": desk}, Curve.PERCEPTUAL)
    engine.handle(fader("fader.1", 0.5))
    engine.handle(fader("master", 0.5))
    assert desk.sent == [(B, pytest.approx(0.25)), (B, pytest.approx(0.0625))]


def test_lights_that_start_off_are_turned_on_by_their_fader():
    controls = {"fader.1": ControlMapping("fader.1", Action.BRIGHTNESS, ("desk",))}
    desk = RecordingQueue(FakeDevice("desk"))
    engine = Engine(controls, {"desk": desk}, Curve.LINEAR, power={"desk": False})
    engine.handle(fader("fader.1", 0.5))
    assert desk.sent == [(P, True), (B, 0.5)]


def test_master_skips_lights_that_start_off():
    controls = {"master": ControlMapping("master", Action.MASTER_BRIGHTNESS)}
    desk = RecordingQueue(FakeDevice("desk"))
    corner = RecordingQueue(FakeDevice("corner"))
    queues = {"desk": desk, "corner": corner}
    engine = Engine(controls, queues, Curve.LINEAR, power={"desk": False})
    engine.handle(fader("master", 0.5))
    assert desk.sent == []
    assert corner.sent == [(B, 0.5)]


def test_devices_added_later_are_controlled():
    controls = {"fader.1": ControlMapping("fader.1", Action.BRIGHTNESS, ("desk",))}
    engine = Engine(controls, {}, Curve.LINEAR)
    engine.handle(fader("fader.1", 0.3))
    desk = RecordingQueue(FakeDevice("desk"))
    engine.add_device("desk", desk, on=False)
    engine.handle(fader("fader.1", 0.5))
    assert desk.sent == [(P, True), (B, 0.5)]


def test_removed_devices_are_skipped_and_keep_their_level_when_added_back():
    controls = {
        "fader.1": ControlMapping("fader.1", Action.BRIGHTNESS, ("desk",)),
        "master": ControlMapping("master", Action.MASTER_BRIGHTNESS),
    }
    desk = RecordingQueue(FakeDevice("desk"))
    engine = Engine(controls, {"desk": desk}, Curve.LINEAR)
    engine.handle(fader("fader.1", 0.4))
    engine.remove_device("desk")
    engine.handle(fader("master", 0.5))
    assert desk.sent == [(B, 0.4)]

    engine.add_device("desk", desk)
    engine.handle(fader("master", 1.0))
    assert desk.sent[-1] == (B, 0.4)