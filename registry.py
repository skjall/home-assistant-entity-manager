"""Getting the registries in front of whoever needs them.

Reading the entity and device registries is cheap; building the hierarchy and
the rename proposals on top of them is not. Anything that only needs to know
what exists asks here and gets the cheap half, loaded once.
"""

import asyncio
import logging
import os
import threading

from app_state import ha_translations, init_client, renamer_state
from ha_websocket import HomeAssistantWebSocket
from json_store import new_lock
from naming_exception_adoption import adopt_exceptions, forget_missing

logger = logging.getLogger(__name__)

# Reading the registries takes a socket and a second; only one caller does it.
_loading = new_lock()

# What Home Assistant says when anything the restructurer reads has changed.
REGISTRY_EVENTS = (
    "entity_registry_updated",
    "device_registry_updated",
    "area_registry_updated",
    "floor_registry_updated",
)


class RegistryWatch:
    """Knows whether the registries read last are still what Home Assistant holds.

    Loading once and keeping it meant an entity added after the start stayed
    unknown until the add-on was restarted. Reading afresh on every question
    costs a tenth of a second, and the panel asks once per row on every
    keystroke. So one connection listens for the registries changing, and the
    next question after a change reads them again.

    Without that connection nothing can vouch for the copy held, and every
    question reads afresh: slower, never stale.
    """

    def __init__(self) -> None:
        self._listening = False
        self._changed = True
        self._thread = None

    def up_to_date(self) -> bool:
        """Whether the copy read last can be answered from."""
        return self._listening and not self._changed

    def reading(self) -> None:
        """A read starts now; a change arriving during it marks the copy again."""
        self._changed = False

    def changed(self) -> None:
        """The copy held is no longer what Home Assistant has."""
        self._changed = True

    def start(self) -> None:
        """Listen from a thread of its own (idempotent)."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="registry-watch", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        pause = 5
        while True:
            try:
                loop.run_until_complete(self._listen())
            except Exception as error:  # noqa: BLE001 - the watch must outlive any one connection
                logger.warning(
                    "Lost the registry watch (%s); reading the registries afresh on every request until it is back",
                    error,
                )
            self._listening = False
            self.changed()
            loop.run_until_complete(asyncio.sleep(pause))
            pause = min(pause * 2, 300)

    async def _listen(self) -> None:
        ws = HomeAssistantWebSocket(_ws_url(), _token())
        await ws.connect()
        try:
            for event in REGISTRY_EVENTS:
                await ws.subscribe_events(event, None)
            # Whatever changed while nobody listened is not known.
            self.changed()
            self._listening = True
            logger.info("Watching the registries for changes")
            while True:
                message = await ws._receive_message()
                if message.get("type") == "event":
                    self.changed()
        finally:
            self._listening = False
            await ws.disconnect()


registry_watch = RegistryWatch()
# Reads finished so far; a caller who waited for one is answered by it.
_reads_done = 0


def _token() -> str:
    return os.getenv("HA_TOKEN", os.getenv("SUPERVISOR_TOKEN"))


def _ws_url() -> str:
    base_url = os.getenv("HA_URL")
    return (
        base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"
        if base_url
        else "ws://supervisor/core/websocket"
    )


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
    if restructurer.entities and registry_watch.up_to_date():
        return
    global _reads_done
    asked_after = _reads_done
    # Whoever arrives while the first caller is still reading waits here and
    # then takes that read, which began after they asked; without this every
    # one of them would open its own socket and read the whole registry again.
    with _loading:
        if restructurer.entities and (registry_watch.up_to_date() or _reads_done != asked_after):
            return
        registry_watch.reading()
        await _load_registry(restructurer)
        _reads_done += 1


async def _load_registry(restructurer) -> None:
    """Reads the registries once. Runs only under _loading."""
    ws = HomeAssistantWebSocket(_ws_url(), _token())
    try:
        await ws.connect()
        await restructurer.load_structure(ws)
        await sync_ha_language(ws)
        _tidy_entity_rules(restructurer)
    except Exception as error:
        # A failed read vouches for nothing; the next question tries again.
        registry_watch.changed()
        logger.warning("Could not load the registries: %s", error)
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
