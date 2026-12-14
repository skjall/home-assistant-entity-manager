"""Getting the registries in front of whoever needs them.

Reading the entity and device registries is cheap; building the hierarchy and
the rename proposals on top of them is not. Anything that only needs to know
what exists asks here and gets the cheap half, loaded once.
"""

import asyncio
import logging
import threading
from typing import TYPE_CHECKING, Awaitable, Callable

from app_state import ha_token, ha_translations, init_client, renamer_state, ws_url
from ha_websocket import HomeAssistantWebSocket
from naming_exception_adoption import adopt_exceptions, forget_missing

if TYPE_CHECKING:
    from entity_restructurer import EntityRestructurer

logger = logging.getLogger(__name__)

# What Home Assistant says when anything the restructurer reads has changed.
REGISTRY_EVENTS = (
    "entity_registry_updated",
    "device_registry_updated",
    "area_registry_updated",
    "floor_registry_updated",
)


class RegistryWatch:
    """Keeps the registries held here what Home Assistant holds.

    Loading once and keeping it meant an entity added after the start stayed
    unknown until the add-on was restarted. Reading afresh on every question
    costs a tenth of a second, and the panel asks once per row on every
    keystroke. So one connection listens for the registries changing, and the
    next question after a change reads them again.

    Without that connection nothing can vouch for the copy held, and every
    question reads afresh: slower, never stale.
    """

    def __init__(self, listening: bool = False) -> None:
        """``listening`` says a copy is held and current; for tests, which have no Home Assistant."""
        self._listening = listening
        # Changes seen, and the count a successful read started at: the copy is
        # current while the two agree. Counting rather than a flag, so a read
        # still in flight never makes the copy look current early.
        self._changes = 0
        self._read_at = 0 if listening else -1
        self._thread = None
        self._connected = False
        # Reading takes a socket and a tenth of a second; only one caller does
        # it. Not reentrant, and never waited for by blocking: callers come
        # from request threads and from the MCP server's one loop alike, and a
        # second coroutine on that loop must wait too, not walk through.
        self._reading = threading.Lock()
        self._starting = threading.Lock()
        # Reads started, and the number of the last one that succeeded.
        self._reads_started = 0
        self._last_good_read = 0

    async def keep_current(self, held: Callable[[], bool], read: Callable[[], Awaitable[bool]]) -> None:
        """Run ``read`` unless the copy ``held`` reports is still current.

        ``read`` answers whether it succeeded; a failed read vouches for
        nothing, and the next question tries again.
        """
        if held() and self._up_to_date():
            return
        asked_after = self._reads_started
        # Whoever arrives while another caller is reading waits here and then
        # takes that read, which began after they asked; without this every one
        # of them would open its own socket and read the whole registry again.
        # Polled rather than awaited in a worker thread: a caller cancelled
        # while waiting must not take the lock afterwards and keep it.
        while not self._reading.acquire(blocking=False):
            await asyncio.sleep(0.01)
        try:
            # A read that finished while this caller waited answers it too,
            # unless something changed while that read was running.
            taken = self._last_good_read > asked_after and self._read_at == self._changes
            if held() and (self._up_to_date() or taken):
                return
            self._reads_started += 1
            number, started_at = self._reads_started, self._changes
            # A change arriving during the read moves the count past it, so the
            # copy is not current afterwards either.
            if await read():
                self._read_at = started_at
                self._last_good_read = number
        finally:
            self._reading.release()

    def _up_to_date(self) -> bool:
        return self._listening and self._read_at == self._changes

    def start(self) -> None:
        """Listen from a thread of its own (idempotent).

        Without a token there is nothing to listen with, and every question
        reads afresh - serially, one read answering whoever waited for it.
        """
        if not ha_token():
            logger.warning("No Home Assistant token; the registries are read afresh on every request")
            return
        with self._starting:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name="registry-watch", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        pause = 5
        while True:
            self._connected = False
            try:
                loop.run_until_complete(self._listen())
            except Exception as error:  # noqa: BLE001 - the watch must outlive any one connection
                logger.warning(
                    "Lost the registry watch (%s); reading the registries afresh on every request until it is back",
                    error,
                )
            self._listening = False
            self._changes += 1
            # Backing off is for a Home Assistant that is not answering; one that
            # was listened to and then dropped is retried as quickly as at first.
            pause = 5 if self._connected else pause
            loop.run_until_complete(asyncio.sleep(pause))
            pause = min(pause * 2, 300)

    async def _listen(self) -> None:
        ws = HomeAssistantWebSocket(ws_url(), ha_token())
        try:
            # Inside the try: a connection refused at authentication is
            # closed as well, not left open on every retry.
            await ws.connect()
            for event in REGISTRY_EVENTS:
                await ws.subscribe_events(event, None)
            # Whatever changed while nobody listened is not known.
            self._changes += 1
            self._listening = True
            self._connected = True
            logger.info("Watching the registries for changes")
            while True:
                message = await ws._receive_message()
                if message.get("type") == "event":
                    self._changes += 1
        finally:
            self._listening = False
            await ws.disconnect()


registry_watch = RegistryWatch()


async def sync_ha_language(ws) -> None:
    """Follow Home Assistant's language and load the names it uses.

    Home Assistant is the one place a user sets their language, and its own
    translations cover far more languages than this add-on could maintain.
    """
    rules = renamer_state["naming_rules"]
    try:
        config = await ws.get_config()
        language = (config.get("language") or "").split("-")[0]
    except Exception as error:
        logger.warning("Could not read the Home Assistant language: %s", error)
        language = rules.language
    if language and language != rules.language:
        logger.info("Following the Home Assistant language: %s", language)
        rules.set_language(language)
        renamer_state["type_mappings"]._refresh_user_view()
    integrations = {
        entity.get("platform") for entity in renamer_state["restructurer"].entities.values() if entity.get("platform")
    }
    await ha_translations.load(ws, rules.language, integrations)
    # The English names of the device classes say which supplied names mean the
    # same thing as their class; one call, no integrations needed.
    if rules.language != "en":
        await ha_translations.load(ws, "en")


async def ensure_registry_loaded() -> None:
    """Make sure the entity list is there and current, without the cost of a full hierarchy.

    Reading the registries takes about a tenth of a second; the states and the
    rename suggestions that /api/hierarchy also builds take ten times that and
    say nothing about how far a rule reaches. Read again whenever Home
    Assistant changed them since; see RegistryWatch.
    """
    restructurer = renamer_state.get("restructurer")
    if restructurer is None:
        await init_client()
        restructurer = renamer_state["restructurer"]
    await registry_watch.keep_current(lambda: bool(restructurer.entities), lambda: _load_registry(restructurer))


async def _load_registry(restructurer: "EntityRestructurer") -> bool:
    """Read the registries once; whether that worked."""
    ws = HomeAssistantWebSocket(ws_url(), ha_token())
    try:
        await ws.connect()
        await restructurer.load_structure(ws)
        await sync_ha_language(ws)
        _tidy_entity_rules(restructurer)
        return True
    except Exception as error:
        logger.warning("Could not load the registries: %s", error)
        return False
    finally:
        try:
            await ws.disconnect()
        except Exception:
            pass


def _tidy_entity_rules(restructurer) -> None:
    """Bring the entity-specific rules in step with the registry just read.

    Both steps want to know which entities exist, which is only true here.
    Neither is worth failing a load over: a rule list that is a little out of
    date still names every entity correctly.
    """
    overrides = renamer_state.get("naming_overrides")
    rules = renamer_state.get("naming_rules")
    if overrides is None or rules is None:
        return
    try:
        adopt_exceptions(overrides, rules, restructurer)
        forget_missing(overrides, rules, restructurer)
    except Exception as error:  # noqa: BLE001 - never lose the registry over housekeeping
        logger.warning("Could not tidy the rules written for single entities: %s", error)
