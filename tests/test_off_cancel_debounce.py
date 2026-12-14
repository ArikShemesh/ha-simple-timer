"""The coupled auto-cancel is debounced: a reconnecting device must not
kill a running timer with a transient off.

A device that is reconnecting - a board rebooting, a dropped connection -
can publish a brief default "off" before its real state arrives. Cancelling
the timer on that single event is the "timer silently vanishing" failure
mode: a two hour timer dies because an integration blinked for a second.

The fix holds the cancel for OFF_CANCEL_DEBOUNCE_SECONDS and re-checks
everything before committing it:

* the timer must still be active - it may have finished or been cancelled;
* the device must still be definitively off - it may have come back;
* reverse mode is still excluded, exactly as before.

A real off still cancels the timer, just after the window, and
`unavailable` still cancels nothing. The rows in test_climate_domain.py
pin the rest of the coupled-cancel contract; this file owns the window.
"""
import asyncio
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from ha_harness import load

sensor_module = load("sensor")
TimerRuntimeSensor = sensor_module.TimerRuntimeSensor

NOW = datetime(2026, 5, 1, 9, 0, 0)


def _state(value):
    """A state object, or None for "HA has no state for this entity"."""
    if value is None:
        return None
    st = MagicMock()
    st.state = value
    return st


def _event(old, new):
    ev = MagicMock()
    ev.data = {"old_state": _state(old), "new_state": _state(new)}
    return ev


class FakeTask:
    """Stands in for the asyncio.Task hass.async_create_task returns.

    Cancelling closes the coroutine, mirroring asyncio: a cancelled task
    never runs it. That keeps the suite free of "never awaited" warnings
    and makes a cancelled commit impossible to drive by accident.
    """

    def __init__(self, coro):
        self.coro = coro
        self.cancelled = False
        self._done = False

    def done(self):
        return self._done

    def cancel(self):
        self.cancelled = True
        self._done = True
        self.coro.close()


def coroutine_tasks(sensor):
    """The queued tasks holding a real coroutine, i.e. the debounce commit.

    Other queued work (stopping the accumulation) is a mock call and is
    not a coroutine, so it is filtered out here.
    """
    return [t for t in sensor.queued if asyncio.iscoroutine(t.coro)]


class OffCancelDebounceTestBase(unittest.IsolatedAsyncioTestCase):
    """Fixtures build the sensor through object.__new__, per repo convention.

    Queued coroutines are captured rather than run, so the test drives the
    debounce window deliberately instead of racing a background task.
    Anything left unrun is closed on cleanup.
    """

    def setUp(self):
        self._real_utcnow = sensor_module.dt_util.utcnow
        sensor_module.dt_util.utcnow = lambda: NOW

        # asyncio is a shared module object; restore it in tearDown or later
        # suites silently skip their real waits.
        self._real_sleep = sensor_module.asyncio.sleep
        self.slept = []

    def tearDown(self):
        sensor_module.dt_util.utcnow = self._real_utcnow
        sensor_module.asyncio.sleep = self._real_sleep

    def make_sensor(self, device_state="off", entity="switch.boiler",
                    timer_state="active"):
        s = object.__new__(TimerRuntimeSensor)
        s.hass = MagicMock()
        s._log = MagicMock()
        s._switch_entity_id = entity
        s._stop_event_received = False
        s._timer_state = timer_state
        s._timer_reverse_mode = False
        s._watchdog_message = None
        s._last_on_timestamp = None
        s._default_timer_enabled = False
        s._default_timer_duration = 0
        s._default_timer_unit = "min"
        s._default_timer_reverse_mode = False
        s._off_cancel_task = None

        s.async_cancel_timer = AsyncMock()
        s.async_start_timer = MagicMock()
        s._start_realtime_accumulation = MagicMock()
        s._stop_realtime_accumulation = MagicMock()
        s.async_write_ha_state = MagicMock()

        s._states = {}
        if device_state is not None and entity:
            s._states[entity] = _state(device_state)
        s.hass.states.get = lambda eid: s._states.get(eid)

        s.queued = []

        def create_task(coro):
            task = FakeTask(coro)
            s.queued.append(task)
            return task

        s.hass.async_create_task = create_task
        self.addCleanup(self._close_queued, s)
        return s

    @staticmethod
    def _close_queued(sensor):
        for task in sensor.queued:
            task.coro.close()

    def hold_window(self, on_sleep=None):
        """Make the debounce wait instant and recorded.

        `on_sleep` fires during the wait, which is how a test plays out the
        events that happen WHILE the device is supposed to be off: the
        device coming back, the timer finishing, the entity disappearing.
        """
        async def fake_sleep(seconds):
            self.slept.append(seconds)
            if on_sleep is not None:
                on_sleep()

        sensor_module.asyncio.sleep = fake_sleep


class SchedulingTestCase(OffCancelDebounceTestBase):
    """What a definitive off queues - and what it must never queue."""

    def test_a_definitive_off_schedules_the_cancel_but_does_not_run_it(self):
        s = self.make_sensor(device_state="on")
        s._handle_switch_change(_event("on", "off"))

        # Held back, not immediate: the device may be reconnecting.
        s.async_cancel_timer.assert_not_awaited()
        self.assertIsNotNone(s._off_cancel_task)
        self.assertEqual(len(coroutine_tasks(s)), 1)

    def test_unavailable_still_schedules_nothing(self):
        """The existing rule survives the debounce: not answering is not off."""
        for dropped in ("unavailable", "unknown"):
            with self.subTest(state=dropped):
                s = self.make_sensor(device_state="on")
                s._handle_switch_change(_event("on", dropped))

                self.assertIsNone(s._off_cancel_task)
                self.assertEqual(coroutine_tasks(s), [])

    def test_reverse_mode_still_schedules_nothing(self):
        s = self.make_sensor(device_state="on")
        s._timer_reverse_mode = True
        s._handle_switch_change(_event("on", "off"))

        self.assertIsNone(s._off_cancel_task)
        self.assertEqual(coroutine_tasks(s), [])

    def test_an_idle_instance_schedules_nothing(self):
        s = self.make_sensor(device_state="on", timer_state="idle")
        s._handle_switch_change(_event("on", "off"))

        self.assertIsNone(s._off_cancel_task)
        self.assertEqual(coroutine_tasks(s), [])

    def test_a_second_off_keeps_the_original_deadline(self):
        """The window must not slide while the device stays off."""
        s = self.make_sensor(device_state="off")
        s._handle_switch_change(_event("on", "off"))
        first = s._off_cancel_task

        s._handle_switch_change(_event("off", "off"))

        self.assertIs(s._off_cancel_task, first)
        self.assertEqual(len(coroutine_tasks(s)), 1)


class SignOfLifeTestCase(OffCancelDebounceTestBase):
    """Any active edge cancels the pending commit - that is the blip fix."""

    def test_a_device_that_blinks_back_is_not_cancelled(self):
        """The reported failure: the board reboots, publishes off for a
        second, then comes back. The pending commit must be CANCELLED, not
        merely ignored - a task left running would still fire on deadline."""
        s = self.make_sensor(device_state="on")
        s._handle_switch_change(_event("on", "off"))
        pending = s._off_cancel_task

        s._handle_switch_change(_event("off", "on"))

        self.assertTrue(pending.cancelled)
        self.assertIsNone(s._off_cancel_task)
        s.async_cancel_timer.assert_not_awaited()

    def test_a_climate_returning_to_a_mode_is_also_sign_of_life(self):
        s = self.make_sensor(device_state="cool", entity="climate.ac")
        s._handle_switch_change(_event("cool", "off"))
        pending = s._off_cancel_task

        s._handle_switch_change(_event("off", "heat"))

        self.assertTrue(pending.cancelled)
        s.async_cancel_timer.assert_not_awaited()

    async def test_a_coming_back_during_the_window_also_saves_the_timer(self):
        """The second line of defence: even with the task past its cancel
        point, the re-check sees the device is back and leaves it alone."""
        s = self.make_sensor(device_state="on")
        s._handle_switch_change(_event("on", "off"))

        def device_returns():
            s._states["switch.boiler"] = _state("on")

        self.hold_window(on_sleep=device_returns)
        await s._off_cancel_task.coro

        s.async_cancel_timer.assert_not_awaited()


class CommitTestCase(OffCancelDebounceTestBase):
    """The commit re-checks everything before it touches the timer."""

    async def test_a_device_still_off_cancels_after_the_window(self):
        """A real off still cancels - the behaviour users rely on."""
        s = self.make_sensor(device_state="off")
        s._handle_switch_change(_event("on", "off"))
        self.hold_window()

        await s._off_cancel_task.coro

        s.async_cancel_timer.assert_awaited_once()

    async def test_the_commit_waits_the_debounce_window(self):
        s = self.make_sensor(device_state="off")
        s._handle_switch_change(_event("on", "off"))
        self.hold_window()

        await s._off_cancel_task.coro

        self.assertEqual(self.slept, [sensor_module.OFF_CANCEL_DEBOUNCE_SECONDS])

    async def test_a_timer_that_finished_during_the_window_is_left_alone(self):
        s = self.make_sensor(device_state="off")
        s._handle_switch_change(_event("on", "off"))

        def timer_finishes():
            s._timer_state = "idle"

        self.hold_window(on_sleep=timer_finishes)
        await s._off_cancel_task.coro

        s.async_cancel_timer.assert_not_awaited()

    async def test_a_reverse_timer_started_during_the_window_is_not_cancelled(self):
        s = self.make_sensor(device_state="off")
        s._handle_switch_change(_event("on", "off"))

        def reverse_starts():
            s._timer_reverse_mode = True

        self.hold_window(on_sleep=reverse_starts)
        await s._off_cancel_task.coro

        s.async_cancel_timer.assert_not_awaited()

    async def test_an_entity_with_no_state_is_not_cancelled(self):
        """State gone - the entity was removed - is not evidence of off."""
        s = self.make_sensor(device_state="off")
        s._handle_switch_change(_event("on", "off"))

        def entity_gone():
            del s._states["switch.boiler"]

        self.hold_window(on_sleep=entity_gone)
        await s._off_cancel_task.coro

        s.async_cancel_timer.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()