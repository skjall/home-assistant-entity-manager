"""Objects that exist once must exist once even when threads race for them.

Building the client or the reference checker is a read followed by a write. With
several worker threads both can find nothing there and both build; the loser's
object is dropped, and with it whatever it had already fetched.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

import app_state
import reference_cache
import registry

CALLERS = 8


def from_threads(call):
    """Let every thread arrive at the same moment, then call."""
    ready = threading.Barrier(CALLERS)

    def run(_):
        ready.wait()
        return call()

    with ThreadPoolExecutor(max_workers=CALLERS) as pool:
        return list(pool.map(run, range(CALLERS)))


@pytest.fixture
def counted_checker(monkeypatch):
    built = []

    class SlowChecker:
        def __init__(self, base_url, token):
            built.append(self)
            # Widens the window a real constructor leaves open anyway.
            time.sleep(0.05)

        def invalidate_cache(self):
            pass

    monkeypatch.setattr(reference_cache, "ReferenceChecker", SlowChecker)
    monkeypatch.setattr(reference_cache, "_reference_checker", None)
    return built


def test_the_reference_checker_is_built_once(counted_checker):
    checkers = from_threads(reference_cache.get_reference_checker)

    assert len(counted_checker) == 1
    assert all(checker is checkers[0] for checker in checkers)


def test_invalidating_reaches_the_checker_everyone_shares(counted_checker):
    dropped = []
    checker = reference_cache.get_reference_checker()
    checker.invalidate_cache = lambda: dropped.append(True)

    reference_cache.invalidate_reference_checker_cache()

    assert dropped == [True]


@pytest.fixture
def counted_client(monkeypatch):
    built = []

    class SlowClient:
        def __init__(self, base_url, token):
            built.append(self)
            time.sleep(0.05)

    monkeypatch.setattr(app_state, "HomeAssistantClient", SlowClient)
    monkeypatch.setattr(app_state, "EntityRestructurer", lambda *a, **k: object())
    monkeypatch.setitem(app_state.renamer_state, "client", None)
    monkeypatch.setitem(app_state.renamer_state, "restructurer", None)
    return built


def test_the_home_assistant_client_is_built_once(counted_client):
    clients = from_threads(lambda: asyncio.run(app_state.init_client()))

    assert len(counted_client) == 1
    assert all(client is clients[0] for client in clients)
    assert app_state.renamer_state["restructurer"] is not None


@pytest.fixture
def counted_bridge(monkeypatch):
    attempts = []

    async def connect():
        attempts.append(True)
        await asyncio.sleep(0.05)
        app_state.renamer_state["mqtt_bridge"] = "bridge"
        return "bridge"

    monkeypatch.setattr(app_state, "_connect_mqtt_bridge", connect)
    monkeypatch.setitem(app_state.renamer_state, "mqtt_bridge", None)
    monkeypatch.setitem(app_state.renamer_state, "mqtt_bridge_tried", False)
    monkeypatch.setenv("ENABLE_Z2M_BRIDGE", "true")
    return attempts


def test_the_broker_is_contacted_once(counted_bridge):
    bridges = from_threads(lambda: asyncio.run(app_state.ensure_mqtt_bridge()))

    assert counted_bridge == [True]
    assert bridges == ["bridge"] * CALLERS


@pytest.fixture
def counted_registry(monkeypatch):
    reads = []

    class FakeRestructurer:
        def __init__(self):
            self.entities = {}

        async def load_structure(self, ws):
            reads.append(True)
            await asyncio.sleep(0.05)
            self.entities = {"sensor.a": {}}

    class FakeSocket:
        async def connect(self):
            pass

        async def disconnect(self):
            pass

    async def nothing(ws):
        pass

    monkeypatch.setattr(registry, "HomeAssistantWebSocket", lambda *a, **k: FakeSocket())
    monkeypatch.setattr(registry, "sync_ha_language", nothing)
    monkeypatch.setitem(app_state.renamer_state, "restructurer", FakeRestructurer())
    return reads


def test_the_registry_is_read_once_for_everyone_waiting(counted_registry):
    """Eight callers, one socket: the rest wait and find the entities there."""
    from_threads(lambda: asyncio.run(registry.ensure_registry_loaded()))

    assert counted_registry == [True]
    assert app_state.renamer_state["restructurer"].entities


def test_an_entity_added_later_is_known_after_the_registry_says_so(counted_registry, monkeypatch):
    """A registry change makes the next question read again; no restart needed."""
    watch = registry.RegistryWatch(listening=True)
    monkeypatch.setattr(registry, "registry_watch", watch)

    asyncio.run(registry.ensure_registry_loaded())
    asyncio.run(registry.ensure_registry_loaded())
    assert counted_registry == [True]

    watch._changes += 1  # what an entity_registry_updated event does
    asyncio.run(registry.ensure_registry_loaded())
    assert counted_registry == [True, True]


def test_without_the_watch_every_question_reads_afresh(counted_registry, monkeypatch):
    """Nothing vouches for the copy held, so it is never answered from."""
    monkeypatch.setattr(registry, "registry_watch", registry.RegistryWatch())

    asyncio.run(registry.ensure_registry_loaded())
    asyncio.run(registry.ensure_registry_loaded())

    assert counted_registry == [True, True]


def test_a_change_during_a_read_is_not_lost():
    """An event arriving while the registries are read marks the copy again."""
    watch = registry.RegistryWatch(listening=True)
    reads = []

    async def read():
        reads.append(True)
        watch._changes += 1  # an event lands mid-read
        return True

    asyncio.run(watch.keep_current(lambda: False, read))
    asyncio.run(watch.keep_current(lambda: True, read))

    assert reads == [True, True]


def test_a_failed_read_vouches_for_nothing():
    """A read that failed leaves the copy unconfirmed, so the next question reads again."""
    watch = registry.RegistryWatch(listening=True)
    reads = []

    async def read():
        reads.append(True)
        return False

    asyncio.run(watch.keep_current(lambda: False, read))
    # The failed read brought nothing, so nothing is held.
    asyncio.run(watch.keep_current(lambda: False, read))

    assert reads == [True, True]


def test_a_caller_does_not_take_a_read_still_in_flight_for_current():
    """The copy counts as current only once the read that brings it has finished."""
    watch = registry.RegistryWatch(listening=True)
    watch._changes += 1  # an entity was added
    seen = []

    async def read():
        # Another caller asks while this read is still running.
        seen.append(watch._up_to_date())
        return True

    asyncio.run(watch.keep_current(lambda: True, read))

    assert seen == [False]
    assert watch._up_to_date()


def test_a_waiter_does_not_take_a_read_that_missed_a_change():
    """An entity added while another caller was reading is not lost to whoever waited."""
    watch = registry.RegistryWatch(listening=True)
    watch._changes += 1
    reads = []

    async def read():
        reads.append(True)
        if len(reads) == 1:
            watch._changes += 1  # the event lands while this read runs
        return True

    asked_before = watch._reads_started
    asyncio.run(watch.keep_current(lambda: True, read))
    # A second caller that asked before the first read began:
    watch_asked = watch._last_good_read > asked_before and watch._read_at == watch._changes
    asyncio.run(watch.keep_current(lambda: True, read))

    assert not watch_asked
    assert reads == [True, True]


def test_two_callers_on_one_event_loop_read_once():
    """The MCP server asks from one loop; the second caller must wait, not read alongside."""
    watch = registry.RegistryWatch(listening=True)
    watch._changes += 1
    held = []
    reads = []

    async def read():
        reads.append(True)
        await asyncio.sleep(0.05)
        held.append(True)
        return True

    async def both():
        await asyncio.gather(watch.keep_current(lambda: bool(held), read), watch.keep_current(lambda: bool(held), read))

    asyncio.run(both())

    assert reads == [True]
