#!/usr/bin/env python3
"""
Home Assistant Entity Restructurer

Creates completely new entity IDs based on the actual structure:
- Area
- Device
- Entity (what it is)

Integrates with:
- HierarchyManager: For cascade updates when renaming areas/devices
- TypeMappings: For multilingual entity type translations
"""

from collections import defaultdict
import logging
import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ha_client import HomeAssistantClient
import ha_names
from ha_names import shown_name
from hierarchy_manager import normalize_name
from naming_canon import canon
from naming_display import DEFAULT_CASE, normalize_display
from naming_overrides import NamingOverrides
from naming_rules import KIND_PRIORITY
from naming_templates import NamingTemplates

# Import new modules - optional for backward compatibility
try:
    from hierarchy_manager import HierarchyManager
except ImportError:
    HierarchyManager = None

try:
    from type_mappings import TypeMappings
except ImportError:
    TypeMappings = None

logger = logging.getLogger(__name__)

# A host name, an address or a hardware address identifies a machine and says
# nothing about what an entity is. Integrations sometimes supply one as the
# entity name; taken literally it would become the entity's name and its ID.
# Matter numbers its endpoints and puts the number into the entity name, even
# where a device has only one: "Identifizieren (1)".
_ENDPOINT_NUMBER = re.compile(r"^(.*\S)\s*\((\d+)\)$")

# Some integrations put what tells two entities of a device apart in brackets:
# devolo names one sensor per peer adapter, "PLC uplink PHY rate (PWL-052-100)".
_BRACKETED = re.compile(r"^(.*\S)\s*\(([^()]+)\)$")

_IDENTIFIER = re.compile(
    r"^(?:"
    r"\d{1,3}(?:\.\d{1,3}){3}"  # 10.2.10.103
    r"|[0-9a-f]{2}(?:[:-][0-9a-f]{2}){5}"  # 3c:22:fb:01:02:03
    r"|[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.[A-Za-z]{2,}"  # wap-001.h01.lh.lan
    r")$",
    re.IGNORECASE,
)


class EntityRestructurer:
    """
    Restructures Home Assistant entity names based on hierarchy.

    Generates new entity IDs following the pattern:
    {domain}.{area}_{device}_{entity_type}

    And friendly names like:
    "{Area} {Device} {EntityType}"
    """

    def __init__(
        self,
        client: HomeAssistantClient,
        naming_overrides: Optional[NamingOverrides] = None,
        type_mappings: Optional[Any] = None,
        naming_templates: Optional[NamingTemplates] = None,
        language: str = "en",
        ha_translations: Optional[Any] = None,
        naming_state: Optional[Any] = None,
    ):
        """
        Initialize the entity restructurer.

        Args:
            client: Home Assistant REST API client
            naming_overrides: Optional override storage for custom names
            type_mappings: Optional TypeMappings instance for translations
            naming_templates: Optional naming-template configuration
            language: Language code for translations (default: "en")
            naming_state: Optional record of the names this add-on wrote, so a
                name it wrote before comes back exactly instead of being taken
                apart again
        """
        self.client = client
        self.devices = {}
        self.areas = {}
        self.floors = {}
        self.entities = {}
        # Only one registry load at a time; see load_structure.
        self._loading = threading.RLock()
        self.naming_overrides = naming_overrides or NamingOverrides()
        self.naming_templates = naming_templates or NamingTemplates()
        self.naming_state = naming_state
        # Home Assistant's own entity names, in the language it is set to.
        self.ha_translations = ha_translations
        self._language = language
        # How the entity part of each name was decided, keyed by entity_id.
        # Filled by build_naming_context; read by the hierarchy endpoint.
        self.last_resolutions: Dict[str, Dict[str, Any]] = {}
        # Which proposals only got an id by numbering away from another entity.
        # Filled by deduplicate_entity_ids; read by the hierarchy endpoint.
        self.last_numbering: Dict[str, Dict[str, Any]] = {}

        # Initialize type mappings for translations
        if type_mappings:
            self.type_mappings = type_mappings
        elif TypeMappings:
            self.type_mappings = TypeMappings()
        else:
            self.type_mappings = None

        # Initialize hierarchy manager for cascade updates
        if HierarchyManager:
            self.hierarchy_manager = HierarchyManager(self.naming_overrides)
        else:
            self.hierarchy_manager = None

        # Built-in entity type mappings used when TypeMappings is unavailable.
        self.entity_types = {
            "light": "light",
            "switch": "switch",
            "sensor": {
                "temperature": "temperature",
                "humidity": "humidity",
                "power": "power",
                "energy": "energy",
                "battery": "battery",
                "illuminance": "illuminance",
                "motion": "motion",
                "co2": "co2",
                "pressure": "pressure",
                "voltage": "voltage",
                "current": "current",
            },
            "binary_sensor": {
                "motion": "motion",
                "door": "door",
                "window": "window",
                "smoke": "smoke",
                "moisture": "moisture",
                "connectivity": "connectivity",
            },
            "climate": "climate",
            "cover": "cover",
            "media_player": "media_player",
        }

    @property
    def language(self) -> str:
        rules = getattr(self.type_mappings, "rules", None)
        return rules.language if rules is not None else self._language

    @language.setter
    def language(self, value: str) -> None:
        self._language = value

    @staticmethod
    async def _list_registry(ws_client: Any, registry: str) -> List[Dict[str, Any]]:
        """Return all entries from a Home Assistant registry."""
        message_id = await ws_client._send_message({"type": f"config/{registry}_registry/list"})
        response = await ws_client._receive_message()
        while response.get("id") != message_id:
            response = await ws_client._receive_message()
        if not response.get("success"):
            raise RuntimeError(f"Failed to load {registry} registry: {response}")
        return response.get("result", [])

    @staticmethod
    def _index_registry(
        entries: List[Dict[str, Any]],
        primary_key: str,
        fallback_key: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Index registry entries and normalize a renamed identifier field."""
        indexed = {}
        for entry in entries:
            entry_id = entry.get(primary_key) or (entry.get(fallback_key) if fallback_key else None)
            if not entry_id:
                logger.warning("Ignoring registry entry without %s: %s", primary_key, entry)
                continue
            normalized = dict(entry)
            normalized.setdefault(primary_key, entry_id)
            indexed[entry_id] = normalized
        return indexed

    async def load_structure(self, ws_client: Optional[Any] = None) -> None:
        """
        Load the complete structure from Home Assistant via WebSocket.

        Populates:
        - self.floors: Dict of floor_id -> floor data
        - self.areas: Dict of area_id -> area data
        - self.devices: Dict of device_id -> device data
        - self.entities: Dict of entity_id -> entity data
        - self.hierarchy_manager: If available, also populated for cascade updates

        One load at a time: several requests may ask for fresh registries at
        once, and two loads running together would leave readers looking at a
        mixture of both. The second caller waits and then sees the first
        caller's result.
        """
        with self._loading:
            await self._load_structure(ws_client)

    async def _load_structure(self, ws_client: Optional[Any]) -> None:
        """Read the registries and replace what this object holds."""
        # If no WebSocket client was provided, use REST API fallback
        if not ws_client:
            logger.warning("No WebSocket client available, using limited mode")
            self.areas = {}
            self.floors = {}
            self.devices = {}
            self.entities = {}
            return

        registry_specs = (
            ("floors", "floor", "floor_id", "id", logging.WARNING),
            ("areas", "area", "area_id", "id", logging.ERROR),
            ("devices", "device", "id", None, logging.ERROR),
            ("entities", "entity", "entity_id", None, logging.ERROR),
        )
        for attribute, registry, key, fallback_key, error_level in registry_specs:
            try:
                entries = await self._list_registry(ws_client, registry)
                indexed = self._index_registry(entries, key, fallback_key)
                setattr(self, attribute, indexed)
                logger.info("Loaded %d %s registry entries", len(indexed), registry)
            except Exception as error:
                # Floors do not exist on older Home Assistant versions.
                logger.log(error_level, "Failed to load %s registry: %s", registry, error)
                setattr(self, attribute, {})

        maintained_count = sum(1 for entity in self.entities.values() if "maintained" in entity.get("labels", []))
        if maintained_count:
            logger.info("Found %d entities with maintained label", maintained_count)

        await self._load_device_classes(ws_client)

        # Populate hierarchy manager for cascade updates
        if self.hierarchy_manager:
            self._populate_hierarchy_manager()

    async def _load_device_classes(self, ws_client: Any) -> None:
        """Fill in the device class, which the registry list leaves out.

        Home Assistant sends a shortened registry entry that carries no device
        class at all. The states have it for every entity that is loaded; the
        rest are asked for one by one, which is where disabled entities live.
        """
        if not self.entities or not hasattr(ws_client, "get_states"):
            return
        try:
            states = await ws_client.get_states()
        except Exception as error:
            logger.warning("Could not read the states for the device classes: %s", error)
            return

        with_state = set()
        for state in states or []:
            entry = self.entities.get(state.get("entity_id") or "")
            if entry is None:
                continue
            with_state.add(state["entity_id"])
            device_class = (state.get("attributes") or {}).get("device_class")
            if device_class:
                entry["device_class"] = device_class

        if not hasattr(ws_client, "get_entity_registry_entry"):
            return
        asked = 0
        for entity_id, entry in self.entities.items():
            if entity_id in with_state or entry.get("device_class"):
                continue
            try:
                registry_entry = await ws_client.get_entity_registry_entry(entity_id)
            except Exception:
                continue
            asked += 1
            value = registry_entry.get("device_class") or registry_entry.get("original_device_class")
            if value:
                entry["device_class"] = value
        logger.info(
            "Device classes: %d from the states, %d entities asked for one by one",
            len(with_state),
            asked,
        )

    def _populate_hierarchy_manager(self) -> None:
        """Populate the hierarchy manager with loaded data."""
        if not self.hierarchy_manager:
            return

        try:
            self.hierarchy_manager.load_from_ha(
                areas=self.areas,
                devices=self.devices,
                entities=self.entities,
            )
            logger.info("Hierarchy manager populated")
        except Exception as e:
            logger.error(f"Error populating hierarchy manager: {e}")

    def get_entity_type(
        self,
        entity_id: str,
        device_class: Optional[str] = None,
        language: Optional[str] = None,
    ) -> str:
        """
        Determine entity type based on domain and device class.

        Uses TypeMappings for translations if available, otherwise falls back
        to the built-in entity type mappings.

        Args:
            entity_id: The entity ID
            device_class: Optional device class for sensors
            language: Optional language code for translation

        Returns:
            Translated entity type name
        """
        domain = entity_id.split(".")[0]
        lang = language or self.language

        # If type_mappings is available, use it for translation
        if self.type_mappings:
            # Detect integration for more specific translations
            integration = self.type_mappings.detect_integration(entity_id)

            # Use device_class if available, otherwise domain
            type_key = device_class if device_class else domain

            return self.type_mappings.get_translation(
                type_key=type_key,
                language=lang,
                integration=integration,
                domain=domain,
            )

        # Fall back to built-in mappings.
        if domain in ["light", "switch", "climate", "cover", "media_player"]:
            return self.entity_types.get(domain, domain)

        if domain in ["sensor", "binary_sensor"] and device_class:
            type_map = self.entity_types.get(domain, {})
            if isinstance(type_map, dict):
                return type_map.get(device_class, device_class)

        # Fallback: Try to guess from entity name
        entity_name = entity_id.split(".")[-1].lower()
        for key, value in self.entity_types.get(domain, {}).items():
            if key in entity_name:
                return value

        return "sensor"  # Default

    def build_naming_context(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        ignore_exception: bool = False,
        pending_device_name: Optional[str] = None,
        pending_area_id: Optional[str] = None,
    ) -> Dict[str, str]:
        """Build the complete template context for an entity.

        ``ignore_exception`` answers what the entity would be called if it had
        no exception - the one question needed to tell an exception that still
        changes something from one a rule has meanwhile caught up with.

        ``pending_device_name`` and ``pending_area_id`` answer the same question
        for a device that is in the middle of being edited: they are what the
        panel holds and the registry does not yet, whether because the write is
        still to come or because it has not been read back. Until then the
        registry answers with what the integration supplied - for a UniFi access
        point its MAC address, and whatever area the device was in - and that
        answer is what a confirmed rename would write.

        ``pending_area_id`` distinguishes "nothing picked" from "picked, no
        area": ``None`` leaves the stored area alone, ``""`` takes it away.
        """
        domain, _, object_id = entity_id.partition(".")
        entity_reg = self.entities.get(entity_id, {})
        device_id = entity_reg.get("device_id") or ""
        device = self.devices.get(device_id, {}) if device_id else {}

        stored_area = entity_reg.get("area_id") or device.get("area_id") or ""
        # An entity with an area of its own is not moved by its device moving:
        # Home Assistant writes the move onto the device, and the entity stays
        # where it was put. Answering for it under the area the panel holds had
        # the preview disagree with what the rename then wrote.
        follows_device = not entity_reg.get("area_id")
        area_id = pending_area_id if pending_area_id is not None and follows_device else stored_area
        area = self.areas.get(area_id, {}) if area_id else {}
        floor_id = area.get("floor_id") or ""
        floor = self.floors.get(floor_id, {}) if floor_id else {}

        device_class = (
            state_info.get("attributes", {}).get("device_class")
            or entity_reg.get("device_class")
            or entity_reg.get("original_device_class")
            or ""
        )
        registry_id = entity_reg.get("id", "")
        entity_override = (
            self.naming_overrides.get_entity_override(registry_id) if registry_id and not ignore_exception else None
        )

        integration = entity_reg.get("platform") or ""
        if not integration and self.type_mappings:
            integration = self.type_mappings.detect_integration(entity_id) or ""

        raw_device_name = self._device_label(device)
        partial_context = {
            "floor": floor.get("name", ""),
            "floor_id": floor_id,
            # Home Assistant numbers its floors; a basement is -1.
            "floor_level": "" if floor.get("level") is None else str(floor.get("level")),
            "area": area.get("name", ""),
            "area_id": area_id,
            "device": "",
            "device_id": device_id,
            "entity": "",
            "entity_id": object_id,
            "domain": domain,
            "device_class": device_class,
            "manufacturer": device.get("manufacturer", ""),
            "model": device.get("model", ""),
            "integration": integration,
        }
        # Once, and before anything is written into the context: read afterwards,
        # with the typed name already standing in it, this answered about the name
        # being asked about rather than the one the device has. One call either
        # way, which is what the list has always paid for the name it uses.
        stored_device_name = self._base_device_name(raw_device_name, partial_context)
        # What was typed is already a base name - it is the field the interface
        # strips the area prefix out of - so it goes in as it is.
        device_name = pending_device_name if pending_device_name is not None else stored_device_name
        partial_context["device"] = device_name
        # A hypothetical answer must not replace the real one that the entity
        # list reads back out of last_resolutions. A name asked about for a
        # device name or an area that is not written yet is hypothetical in the
        # same way: left behind, it had the list saying a rule decided a name
        # that only the form has.
        # An area asked about that is the one the entity is in makes the answer
        # the real one, which the list may keep.
        # Asked of what came out, not of how it was chosen: the two were
        # worked out from the same question in two places, and a change to one
        # of them would have had hypothetical answers kept as real ones.
        # A name asked about that is the name the device has is not
        # hypothetical: the field holds what the registry holds, which is what
        # typing a name and typing it back leaves. Read as a question either way,
        # the real answer this call worked out was thrown away and the list went
        # on showing the one before it. Worked out only where a name was passed
        # in, which is the form asking and not the list being built.
        asked_for_another_name = pending_device_name is not None and pending_device_name != stored_device_name
        # Both sides of that comparison come out of the same reading above, where
        # "no area" is "" on either side, so a device without one does not read as
        # a question about an area it might be moved to.
        asking_only = ignore_exception or asked_for_another_name or area_id != stored_area
        previous = self.last_resolutions.get(entity_id) if asking_only else None
        partial_context["entity"] = self._base_entity_name(
            entity_id,
            entity_reg,
            state_info,
            entity_override,
            device_class,
            (
                raw_device_name,
                partial_context["area"],
                # The area the name carries is the one it was written under,
                # which is not the one being asked about while a move is
                # staged: taken from the answer alone, the old area stayed in
                # the name and the row read "Bedroom Controller Kitchen
                # Temperature".
                self.areas.get(stored_area, {}).get("name", "") if stored_area else "",
                # Which is the name the device is about to be given where
                # one was typed, so it is in here once, not twice.
                device_name,
                # An integration may still write the name the device had when it
                # was added, or its model, into every entity name.
                device.get("name", ""),
                device.get("model", ""),
            ),
            partial_context,
        )
        if asking_only:
            if previous is None:
                self.last_resolutions.pop(entity_id, None)
            else:
                self.last_resolutions[entity_id] = previous
        return {key: str(value or "") for key, value in partial_context.items()}

    def _base_device_name(self, name: str, context: Dict[str, str]) -> str:
        """Remove hierarchy previously added by a known device template."""
        name = name or ""
        extracted = self.naming_templates.extract_field("device_name", name, "device", context)
        # Deliberately not "is not None": a device with no name of its own is
        # not a device, and rendering "{area} {device}" with nothing for the
        # device leaves the area and a gap where the name belongs. The entity
        # side takes the empty answer, because an entity named after its device
        # alone is an ordinary thing to find.
        if extracted:
            return extracted
        for prefix in (context["floor"], context["area"]):
            if prefix and name.lower().startswith(prefix.lower() + " "):
                name = name[len(prefix) :].strip()
        return name

    def current_name(self, registry: Dict[str, Any]) -> str:
        """The name Home Assistant shows for this registry entry, device name included."""
        return shown_name(registry, self.devices.get(registry.get("device_id") or ""))

    @staticmethod
    def _device_label(device: Dict[str, Any]) -> str:
        """The device's name, or its model where it has none."""
        return ha_names.device_name(device) or device.get("model") or ""

    def _written_name(self, registry: Dict[str, Any]) -> str:
        """The whole name of an entity that carries one of its own, else "".

        Where Home Assistant puts the device name in front itself, the registry
        stores only what follows it; the names this add-on writes and notes,
        and that its templates take apart, are whole ones.
        """
        return self.current_name(registry) if registry.get("name") else ""

    def _our_note(self, registry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The note about this name, if the registry still holds the name it records.

        None when there is no note, or when the registry holds something else
        now - somebody renamed the entity elsewhere, and their wording is not
        ours to take apart.
        """
        if self.naming_state is None:
            return None
        stored = self.naming_state.get(registry.get("id") or "")
        if not stored or not self.naming_state.still_holds(
            stored["applied_name"], registry, self.current_name(registry)
        ):
            return None
        return stored

    def _supplied_type(self, registry: Dict[str, Any], state: Dict[str, Any], prefixes: Tuple[str, ...]) -> str:
        """What the integration calls this entity, without the device in front."""
        native = next(
            (candidate for candidate in (registry.get("original_name"), state.get("original_name")) if candidate),
            "",
        )
        if not native:
            return ""
        return self._without_device_prefix(native, prefixes) or ""

    def _remembered_type(self, registry: Dict[str, Any]) -> Optional[str]:
        """The type part of a name this add-on wrote, if it is still that name.

        ``None`` where there is no note to go by, and also where an older one
        recorded the name without the type part that went into it. ``""`` is a
        note of its own: the name was built out of area and device alone.
        """
        noted = (self._our_note(registry) or {}).get("base_entity")
        return noted if isinstance(noted, str) else None

    def _strip_applied_entity_name(
        self,
        name: str,
        prefixes: Tuple[str, ...],
        context: Optional[Dict[str, str]],
    ) -> str:
        """Remove hierarchy previously added by a known entity-name template."""
        if context is not None:
            extracted = self.naming_templates.extract_field("entity_name", name, "entity", context)
            # "" means the template matched and the type part was empty;
            # None means no template matched. Only the latter falls through.
            if extracted is not None:
                return self._take_prefixes_off(extracted, prefixes)
        return self._take_prefixes_off(name, prefixes)

    def _object_id_words(
        self, entity_id: str, registry: Dict[str, Any], prefixes: Tuple[str, ...], unnamed: bool
    ) -> str:
        """What an older integration left in the object id after the area and device, as words.

        Such an integration supplies no names, and the end of the id is all that
        tells its entities apart ("…_energy_consumed"). Not where that end is
        only the domain this add-on once tacked on ("…_gerateortung"): read back
        as a type, it put the word in again after every rename.
        """
        if registry.get("has_entity_name") or unnamed:
            return ""
        rest = self._take_prefixes_off(
            entity_id.partition(".")[2],
            tuple(normalize_name(prefix) for prefix in prefixes if prefix),
            separator="_",
        )
        domain = entity_id.partition(".")[0]
        # In every language it may have been written in, not only today's.
        written = self.type_mappings.wordings(domain) if self.type_mappings else set()
        written.add(self.get_entity_type(entity_id))
        if rest == domain or rest in {normalize_name(word) for word in written}:
            return ""
        return rest.replace("_", " ").title()

    def _without_the_device_in_front(self, noted: str, applied: str, registry: Dict[str, Any]) -> str:
        """A noted type part without the device name Home Assistant put in front of it.

        Names applied while they showed the device twice (Home Assistant
        2026.12 puts it in front of what is stored) were noted with it -
        "Kammer IT Steckdose Schalter" - and the note outranks every other
        source, so each run rendered the device twice again. Only the device's
        names: the area or a model at the front of a type part is wording
        somebody may have chosen. The caller writes the cleaned part back, so
        the note is corrected once rather than on every read.

        Only where the name applied with the note (``applied``) shows the
        device twice in a row - the mark of that bug; a type part that merely
        begins with the device's name is left as it was chosen. And never down
        to nothing: a type part that is the device name alone stays.
        """
        device = self.devices.get(registry.get("device_id") or "", {})
        for name in (ha_names.device_name(device), device.get("name")):
            # Compared the way _take_prefixes_off compares, or a name it cannot
            # take off would be recognised here and nothing would change.
            # Whole words: "MaxRGB RGB" is no doubled "RGB".
            if name and f" {name} {name} ".lower() in f" {applied} ".lower():
                # The one copy Home Assistant put in front, no more.
                cleaned = self._take_prefixes_off(noted, (name,), once=True)
                if cleaned and cleaned != noted:
                    return cleaned
        return noted

    @staticmethod
    def _take_prefixes_off(name: str, prefixes: Tuple[str, ...], once: bool = False, separator: str = " ") -> str:
        """``name`` without the area and device names in front of it, however often they stand there.

        Once is not enough: Home Assistant 2026.12 puts the device name in
        front of every stored name, and a name stored whole before that shows
        it twice - "Kammer IT Steckdose Kammer IT Steckdose Schalter". Taken
        off once, the second copy became the type part and was rendered again.
        Longest first, so a device name that begins with the area's goes whole.
        ``once`` stops after the first one taken off; ``separator`` is what
        follows a prefix ("_" in an object id).
        """
        known = sorted({prefix for prefix in prefixes if prefix}, key=len, reverse=True)
        taken = True
        while name and taken:
            taken = False
            for prefix in known:
                if name.lower() == prefix.lower():
                    return ""
                if name.lower().startswith(prefix.lower() + separator):
                    name = name[len(prefix) + len(separator) :].strip()
                    if once:
                        return name
                    taken = True
                    break
        return name

    def type_in_the_current_name(
        self,
        entity_id: str,
        context: Optional[Dict[str, str]] = None,
    ) -> str:
        """The type part of the name the entity carries today.

        `build_naming_context` answers what an entity would be called. This
        answers what it is called: the same name with the hierarchy taken off
        and no rule applied. Somebody who wants to keep the German name an
        English-speaking integration supplies needs that word to hand, and
        nothing else in the list holds it.
        """
        registry = self.entities.get(entity_id, {})
        written = self._written_name(registry)
        if not written:
            return ""
        if context is None:
            context = self.build_naming_context(entity_id, {})
        device = self.devices.get(registry.get("device_id") or "", {})
        raw_device_name = self._device_label(device)
        # The area the name carries is the one it was written under, which is
        # not the one being asked about while a move is staged: taken from the
        # context alone, the old area stayed in the name and the row read
        # "Bedroom Controller Kitchen Temperature".
        under = registry.get("area_id") or device.get("area_id") or ""
        prefixes = (
            raw_device_name,
            context.get("area", ""),
            self.areas.get(under, {}).get("name", "") if under else "",
            context.get("device", ""),
            device.get("name", ""),
            device.get("model", ""),
        )
        # The template is tried first, which answers for a name this add-on
        # wrote. It hands back the whole name when nothing matches, and a name
        # the user typed in Home Assistant is exactly that case, so the parts
        # are taken off by hand afterwards - as many as sit in front, since an
        # integration may have written both the area and a device name of the
        # day into it.
        return self._strip_applied_entity_name(written, prefixes, context)

    def _resolve_supplied_name(
        self, name: str, entity_id: str, registry: Dict[str, Any], won_by: str = "original"
    ) -> Dict[str, Any]:
        """
        Decide what a name Home Assistant supplied is called in the user's language.

        Rules win over the supplied name: first a rule on the integration's
        ``translation_key``, then one on the canonical form of the name, then a
        pattern the name fits, then the built-in defaults. A name no rule
        covers is kept as it is.
        """
        candidates: List[Dict[str, Any]] = []
        integration = registry.get("platform") or None
        device = self.devices.get(registry.get("device_id") or "", {})
        model = device.get("model") or None
        # An integration supplies one name for what it measures and what it
        # sets, so a rule may say which of the two it means.
        domain = entity_id.partition(".")[0] or None
        rules = getattr(self.type_mappings, "rules", None) if self.type_mappings else None
        shown = normalize_display(name, rules.display_case if rules is not None else DEFAULT_CASE)
        if self.type_mappings:
            language = self.language
            if rules is not None:
                translation_key = registry.get("translation_key")
                # Whether the user wrote a rule about this entity that is
                # not the domain. The domain anchor is the last resort and
                # stands back where one of them speaks - including one the
                # naming holds back, because the user said something narrower
                # about this entity than "every entity of this kind".
                # The device class is the widest anchor that says what a
                # value measures; the domain is the last of them and says only
                # what kind of thing the entity is. It is for entities whose
                # supplied name is not a type: UniFi names every device tracker
                # after the client it found, so no two of them share anything
                # but their domain.
                device_class = registry.get("device_class") or registry.get("original_device_class")
                asked = {
                    "translation_key": translation_key,
                    "name": name,
                    # A name with a serial number in it is one of as many names
                    # as there are devices; a pattern answers for all of them,
                    # and is tried against the same name.
                    "pattern": name,
                    "device_class": device_class,
                    # As rule_behind asks it: a value of None where an entity id
                    # has no domain in it, and the lookup answers nothing either
                    # way - but the two callers say the same thing.
                    "domain": domain or "",
                }
                # In the order the naming asks them in, out of the one place
                # that says what that order is - the same walk rule_behind
                # makes, so the two cannot drift and a kind added to
                # KIND_PRIORITY is asked about in both.
                narrower = False
                for kind in sorted(asked, key=lambda one: KIND_PRIORITY[one]):
                    # The domain stands back where a narrower rule of the
                    # user's speaks about this entity, even where that rule
                    # changes nothing: a rule that says what the entity already
                    # says is still the user saying which entities this one is
                    # about, and the widest anchor must not overrule it. Asked
                    # about at all only where it could win.
                    if kind == "domain" and narrower:
                        continue
                    rule = rules.find(
                        kind,
                        asked[kind],
                        integration,
                        language,
                        model,
                        # A domain rule is not narrowed to a domain - the API
                        # does not let it be - so asking as though it might be
                        # looked the rule up under scopes nothing can be stored
                        # under, for every entity of the home.
                        None if kind == "domain" else domain,
                    )
                    if rule is None:
                        continue
                    # Before the hold-back below, and meant that way: held back
                    # or not, the user said something narrower about this entity
                    # than "every entity of this kind", and the widest anchor
                    # does not step in over it. A device-class rule is held back
                    # where the entity's own name says more than its class does -
                    # a domain rule says less still, so letting it answer there
                    # would put that name back exactly where it was kept.
                    #
                    # The entity is then named by neither, and nothing is reported
                    # as in force, which is the truth: the class rule does not
                    # name this entity - that is what holding it back means - and
                    # the domain rule is not allowed to. The class rule is still
                    # the user's and still shown, on its own row and in its own
                    # entity list, where it says what it does reach.
                    narrower = narrower or kind != "domain"
                    # Unlike the others, a device-class rule is held back where
                    # the name says more than the class does.
                    if kind == "device_class" and not self._names_the_class(
                        name, entity_id, device_class, rule["targets"].get(language, "")
                    ):
                        continue
                    # Read straight out: a rule is only answered for where it
                    # has a target in this language, which is what the lookup goes
                    # by. A pattern rule is rendered, and that can come back with
                    # nothing: an expression rewritten while this name was being
                    # worked out does not match it any more, and a target that
                    # cannot be filled is not a name. Offered as one, the empty
                    # answer stood first among the candidates - nothing else in
                    # the walk takes it out, since it is not the shown name
                    # either - and the entity was renamed to nothing at all.
                    # Read as the rules read a pattern's target, spaces and all:
                    # a stored target written with one around it - a backup, a
                    # file edited by hand - was compared against the shown name
                    # with them, so a rule that says exactly what the name says
                    # was reported as changing it.
                    offered = (
                        rules.render(rule, name, language)
                        if kind == "pattern"
                        else (rule["targets"][language] or "").strip()
                    )
                    if not offered:
                        continue
                    candidates.append(
                        {
                            "value": offered,
                            "won_by": "rule:user",
                            "rule_id": rule["id"],
                            "matched_on": rules.why(rule, integration, model, domain),
                        }
                    )
            # Only where there is a name to look up. A name that is empty -
            # area and device and no type part - has nothing for Home
            # Assistant to answer, and asking anyway returns the device
            # class, which puts a word back into a name that has none. A
            # rule the user wrote has already had its say above.
            if name:
                # Home Assistant knows its own entities in every language it speaks,
                # which is far more than this add-on could translate itself.
                self._last_ha_source = None
                supplied = self._home_assistant_name(entity_id, registry, language, name)
                if supplied:
                    # What answered, not the name that was asked about: the lookup
                    # goes by this entity's translation key or its device class,
                    # and saying "every entity called X" would claim something
                    # about names that were never looked at.
                    source = self._last_ha_source or {"kind": "home_assistant", "value": canon(name)}
                    candidates.append(
                        {
                            "value": supplied,
                            "won_by": "rule:system",
                            "rule_id": None,
                            "matched_on": {**source, "integration": integration},
                        }
                    )
                detected = integration or self.type_mappings.detect_integration(entity_id)
                # No domain fallback: it would replace a specific name with "Sensor".
                system = self.type_mappings.find_translation(name, language, detected)
                if system and not any(
                    candidate["value"] == system and candidate["won_by"] == "rule:user" for candidate in candidates
                ):
                    candidates.append(
                        {
                            "value": system,
                            "won_by": "rule:system",
                            "rule_id": None,
                            "matched_on": {"kind": "name", "value": canon(name), "integration": detected},
                        }
                    )
        # A translation that numbers what it cannot name loses to a name that
        # names it: Miele's "temperature_zone_2" reads "Temperaturzone 2" while
        # the entity says "Temperaturzone Gefrierzone", and only the zone tells
        # it from its sibling. Nothing else is touched - a translation without
        # a counter stays, even where the name carries an extra word, or the
        # German "PLC-Downlink PHY-Rate" would lose to an English name with a
        # serial number after it. A rule the user wrote always keeps its say.
        candidates = [
            candidate
            for candidate in candidates
            if candidate["won_by"] != "rule:system"
            or not self._counts_rather_than_names(candidate["value"])
            or not self._says_more(name, candidate["value"])
        ]
        # A rule of the user's that says what the name already says has no
        # effect on it, so it is not reported as the source - but it does apply,
        # and the form that corrects the name has to open on it. Sent without it,
        # a correction made a second rule of another kind beside the one in
        # force, and both then named the entity.
        # Exactly the shown name, and not "the same word differently spelled":
        # a target that differs from it at all - in case, in spacing - is a name
        # the rule changes, so that rule wins the name and is reported as its
        # source, and the form opens on it from there. This is for the rule that
        # changes nothing, which is the one the report would otherwise lose.
        # The first of them, in the order the naming asked them in: where two
        # rules of the user's say the same word about one entity, the narrower
        # one is the one in force, and that is the one the form has to open on.
        in_force = next(
            (
                one
                for one in candidates
                if one["value"] == shown and one["won_by"] == "rule:user" and one.get("rule_id")
            ),
            None,
        )
        # A rule or default that only repeats the shown spelling has no effect
        # and is not reported as the source.
        candidates = [candidate for candidate in candidates if candidate["value"] != shown]
        candidates.append({"value": shown, "won_by": won_by, "rule_id": None, "matched_on": None})
        winner = dict(candidates[0])
        winner["applies"] = {"rule_id": in_force["rule_id"], "matched_on": in_force["matched_on"]} if in_force else None
        winner["input"] = name
        winner["normalized"] = winner["value"] != name and winner["won_by"] == won_by
        winner["platform"] = integration
        winner["candidates"] = [{"won_by": c["won_by"], "value": c["value"]} for c in candidates]
        return winner

    @staticmethod
    def _carries_prefix(value: str, prefixes: Tuple[str, ...]) -> bool:
        """Whether an area or device name is still sitting in this name."""
        written = canon(value)
        return any(canon(prefix) and canon(prefix) in written for prefix in prefixes)

    @staticmethod
    def _counts_rather_than_names(value: str) -> bool:
        """Whether a name leans on a bare number to tell one thing from another.

        "Temperaturzone 2" is the second of something it does not name. A
        number that is part of a word - "PHY-Rate 5G", "PM10" - names, and does
        not count.
        """
        return any(part.isdigit() for part in re.split(r"[\s_\-]+", value or "") if part)

    # Set while a read is only a read. Working out a name corrects the note it
    # was built from, which is right when the name is being worked out to be
    # used and wrong when it is being worked out to be counted: the same count,
    # asked twice, would come back different.
    reading_only = False

    def rule_behind(self, entity_id: str, registry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Which rule applies to this entity's type, and what it caught it on.

        Not the same question as which rule the name came from: a rule that
        only repeats what is already shown does not win the name, and still
        applies. Nor is it the same as asking the rules what they match, which
        finds a device-class rule for an entity the naming then refuses it -
        UniFi's "regenerate password" button carries the class "update" and is
        about something else. Both of those made the count over a rule's entity
        list disagree with the list itself.

        It is asked with the name that really went into the rules, so a note or
        a stale supplied name cannot pull the two apart.
        """
        rules = getattr(self.type_mappings, "rules", None) if self.type_mappings else None
        if rules is None:
            return None
        self.build_naming_context(entity_id, registry)
        resolution = self.last_resolutions.get(entity_id) or {}
        if resolution.get("rule_id"):
            caught = resolution.get("matched_on") or {}
            return {
                "rule_id": resolution["rule_id"],
                "kind": caught.get("kind") or "",
                "value": caught.get("value") or "",
            }
        # A rule that only repeats what the entity already says wins nothing and
        # still applies, and the naming has just said which one that was. Asked
        # again from here, every anchor was looked up a second time for every
        # such entity - and the two answers had to agree to be worth anything.
        applies = resolution.get("applies") or None
        if applies and applies.get("rule_id"):
            caught = applies.get("matched_on") or {}
            return {
                "rule_id": applies["rule_id"],
                "kind": caught.get("kind") or "",
                "value": caught.get("value") or "",
            }
        name = resolution.get("input") or ""
        integration = registry.get("platform") or None
        model = (self.devices.get(registry.get("device_id") or "", {}) or {}).get("model") or None
        device_class = registry.get("device_class") or registry.get("original_device_class") or ""
        domain = entity_id.partition(".")[0] or None
        asked = {
            "translation_key": registry.get("translation_key") or "",
            "name": name,
            "pattern": name,
            "device_class": device_class,
            "domain": domain or "",
        }
        # In the order the naming asks them in, out of the one place that says
        # what that order is. Written out here a second time, the two drifted.
        narrower = False
        for kind in sorted(asked, key=lambda one: KIND_PRIORITY[one]):
            # Asked about at all only where it could win, as the naming asks it:
            # the lookup ran for every entity that has a narrower rule in force
            # and its answer was thrown away two lines further down.
            #
            # Stepped over rather than returned from, as the naming steps over
            # it: the domain is the last kind today, so the two come to the same
            # thing - and a kind added after it would have been asked about here
            # and not there, which is the drift this walk was written to stop.
            # The narrower rule is not answered with either: where that one is a
            # device-class rule the naming holds back, it does not name this
            # entity, and saying it did would put the entity in a list whose rule
            # leaves it alone.
            if kind == "domain" and narrower:
                continue
            # Not narrowed to a domain where the domain is what it matches on;
            # see build_naming_context.
            rule = rules.find(
                kind, asked[kind], integration, self.language, model, None if kind == "domain" else domain
            )
            if rule is None:
                continue
            narrower = narrower or kind != "domain"
            if kind == "device_class" and not self._names_the_class(
                name, entity_id, device_class, rule["targets"].get(self.language, "")
            ):
                continue
            # What the rule matches on, not what was held against it: a pattern
            # rule read back by the name it caught said it was written for this
            # one entity, and for every other kind the rule's own spelling is
            # what the reading above this one gives - asked the two ways, the
            # same rule came back with two values.
            return {"rule_id": rule["id"], "kind": kind, "value": rule["match"]["value"]}
        return None

    @staticmethod
    def _only_puts_something_in_front(supplied: str, standing: str) -> bool:
        """Whether a supplied name is the standing one with words in front of it.

        That is what a frozen hierarchy looks like: the type part is still the
        last thing the supplied name says, and everything before it names a
        room or a device the entity has since left. Word for word from the
        back, so "Energie" does not match "Tagesenergie".
        """

        def words(text: str) -> list:
            return [canon(part) for part in re.split(r"[\s_\-]+", text or "") if canon(part)]

        here, there = words(standing), words(supplied)
        return bool(here) and len(there) > len(here) and there[-len(here) :] == here

    @staticmethod
    def _says_more(standing: str, supplied: str) -> bool:
        """Whether a name carries everything another one does, and something else.

        Word for word, so a rewording is not mistaken for an addition: only a
        name that keeps every word and adds one counts. A bare number does not
        count as a word - "Temperaturzone 2" numbers what it cannot name, and
        "Temperaturzone Gefrierzone" says the same thing better.
        """

        def words(text: str) -> set:
            parts = {canon(part) for part in re.split(r"[\s_\-]+", text or "") if part}
            return {part for part in parts if part and not part.isdigit()}

        here, there = words(standing), words(supplied)
        return bool(there) and there < here

    def _names_the_class(self, supplied: str, entity_id: str, device_class: str, target: str = "") -> bool:
        """Whether a supplied name is about the device class at all.

        A rule on a class exists to settle how that class is worded:
        "Firmware-Update" and "Firmware Status" both become "Firmware", and
        "CO2 concentration" becomes "CO2". But integrations put a class on
        entities that are about something else - UniFi gives its "regenerate
        password" button the class "update" - and there the rule is talking
        about a different thing entirely.

        A name is on the subject when it carries the class's own word or the
        one the rule gives it. "Firmware Status" says it with the rule's word,
        "CO2 concentration" with the shorter of the class's two, and
        "Passwort neu generieren" with neither.
        """
        if not supplied:
            return True
        words = {canon(device_class or ""), canon(target or "")}
        if self.ha_translations:
            domain = entity_id.partition(".")[0]
            for language in (self.language, "en"):
                localized = self.ha_translations.device_class_name(domain, device_class, language)
                if localized:
                    words.add(canon(localized))
        written = canon(supplied)
        return any(word and word in written for word in words)

    def _with_discriminator(
        self,
        resolution: Dict[str, Any],
        entity_id: str,
        registry: Dict[str, Any],
        prefixes: Tuple[str, ...],
    ) -> Dict[str, Any]:
        """Keep a bracket that is the only thing telling two names apart.

        A rule or a translation is found by the type, which several entities of
        a device share: all three of devolo's uplink sensors become "PLC-Uplink
        PHY-Rate". What the integration put in brackets says which peer each one
        measures, and a counted-up name would not.
        """
        match = _BRACKETED.match(registry.get("original_name") or "")
        device_id = registry.get("device_id")
        if not match or match.group(2).isdigit() or not device_id:
            return resolution
        discriminator = f"({match.group(2)})"
        if resolution["value"].endswith(discriminator):
            return resolution
        for other_id, other in self.entities.items():
            if other_id == entity_id or other.get("device_id") != device_id:
                continue
            other_match = _BRACKETED.match(other.get("original_name") or "")
            if not other_match or other_match.group(2) == match.group(2):
                continue
            other_name = self._without_device_prefix(other.get("original_name") or "", prefixes)
            if (
                not other_name
                or self._resolve_supplied_name(other_name, other_id, other)["value"] != resolution["value"]
            ):
                continue
            resolution = dict(resolution)
            resolution["value"] = f"{resolution['value']} {discriminator}"
            return resolution
        return resolution

    def _endpoint_number(self, registry: Dict[str, Any]) -> Tuple[str, str]:
        """Matter's endpoint number of this entity, and the one its name keeps.

        Matter writes "Identifizieren (1)" even on a device with a single
        endpoint. The number is worth keeping only where a sibling is supplied
        the same name, and then it ends whatever the name becomes as a plain
        number, "Taste 1", the way a rule carries a number on. It is the
        endpoint's own number, not a count: buttons on endpoints 2 and 5 stay
        "Taste 2" and "Taste 5" when a third one appears. Decided from the
        supplied names alone, on every path, so a note or a name written by an
        earlier run cannot decide it differently.
        """
        match = _ENDPOINT_NUMBER.match(registry.get("original_name") or "")
        if not match:
            return "", ""
        device_id = registry.get("device_id")
        siblings = 0
        if device_id:
            for other in self.entities.values():
                # Siblings are endpoints of the same integration; another one
                # on the device writing "(1)" into a name is not one of them.
                if other.get("device_id") != device_id or other.get("platform") != registry.get("platform"):
                    continue
                other_match = _ENDPOINT_NUMBER.match(other.get("original_name") or "")
                if other_match and other_match.group(1) == match.group(1):
                    siblings += 1
        return match.group(2), match.group(2) if siblings > 1 else ""

    def _without_endpoint_number(self, value: str, registry: Dict[str, Any], ours: bool = False) -> str:
        """``value`` without the endpoint number at its end, however a run wrote it.

        Matter's "(1)" always goes. A plain "1" goes where the number is kept,
        since it comes back then, and from a type part this add-on wrote
        (``ours``) - written while a sibling still needed it, it must not stay
        once the sibling is gone. Elsewhere a trailing number is the name's own.
        """
        supplied, kept = self._endpoint_number(registry)
        if not supplied or not value:
            return value
        plain = (f" {supplied}",) if kept or ours else ()
        for written in (f" ({supplied})", f"({supplied})") + plain:
            if value.endswith(written):
                return value[: -len(written)].rstrip()
        return value

    def _with_endpoint_number(self, resolution: Dict[str, Any], registry: Dict[str, Any]) -> Dict[str, Any]:
        """The resolved type part ending in the endpoint number, where siblings need it.

        What the rules answered is left as they answered it - a "(1)" a rule
        writes is the user's - and the number is added only where it does not
        end the value already.
        """
        _, kept = self._endpoint_number(registry)
        value = resolution.get("value") or ""
        if not kept or not value or value.endswith((f" {kept}", f"({kept})")):
            return resolution
        return {**resolution, "value": f"{value} {kept}"}

    @staticmethod
    def _without_device_prefix(name: str, prefixes: Tuple[str, ...]) -> str:
        """Drop the device's own name from the front of an entity name.

        An integration without native entity names writes the device into every
        entity name it supplies, and it may use the name the device had when it
        was added: "Aqara-Hub-M100-9152 Identify" is an Identify button.
        """
        return EntityRestructurer._take_prefixes_off(name, prefixes, once=True)

    @staticmethod
    def is_identifier(name: str) -> bool:
        """True for a host name, an IP address or a hardware address."""
        return bool(name) and " " not in name and bool(_IDENTIFIER.match(name.strip()))

    def _named_by_translation_key(self, entity_id: str, registry: Dict[str, Any]) -> bool:
        """Whether Home Assistant puts the entity's translation key into words.

        Where its words for the integration could not be read, the key is
        taken as naming the entity, as it was before: not knowing must not
        turn every such entity into its device's name.
        """
        translation_key = registry.get("translation_key")
        if not translation_key:
            return False
        platform = registry.get("platform") or ""
        answer = (
            self.ha_translations.names_the_key(platform, entity_id.partition(".")[0], translation_key, self.language)
            if self.ha_translations
            else None
        )
        if answer is None:
            logger.debug("No translations of %s to tell whether %s is named; keeping its type", platform, entity_id)
            return True
        return answer

    def _home_assistant_name(
        self, entity_id: str, registry: Dict[str, Any], language: str, supplied: str = ""
    ) -> Optional[str]:
        """The name Home Assistant itself uses for this entity's type, if it has one.

        Two things can answer: the word the integration picked for this kind of
        entity, and the device class. The word usually says more and wins - but
        one that only repeats the domain, "switch" on a switch entity, says
        nothing the id does not already say, and there the device class knows
        better: an outlet is an outlet, not a switch.

        The device class is the widest answer there is and says only what an
        entity measures. It translates a name that means the class already, as
        "Temperature" does; it must not overwrite one that says more, or
        "CPU temperature" and "Temperature" on one device become the same name.
        """
        if not self.ha_translations:
            return None
        domain = entity_id.partition(".")[0]
        platform = registry.get("platform") or ""
        device_class = registry.get("device_class") or registry.get("original_device_class")
        by_class = self.ha_translations.device_class_name(domain, device_class, language) if device_class else None
        translation_key = registry.get("translation_key")
        # Only a device class that can actually be put into words takes the
        # question off a domain-repeating key; where it cannot, that key is
        # still the best answer there is.
        says_nothing = bool(by_class) and canon(translation_key or "") == canon(domain)
        if translation_key and not says_nothing:
            by_key = self.ha_translations.translation_key_name(platform, domain, translation_key, language)
            if by_key:
                self._last_ha_source = {"kind": "translation_key", "value": translation_key}
                return by_key
        self._last_ha_source = {"kind": "device_class", "value": device_class or ""}
        if not by_class or not supplied:
            return by_class
        english = self.ha_translations.device_class_name(domain, device_class, "en") or ""
        same_meaning = {canon(device_class), canon(english), canon(by_class)}
        return by_class if canon(supplied) in same_meaning else None

    # Technical values read as words in a name, but stay slugs in an entity ID.
    SPELLED_OUT_FIELDS = ("domain", "device_class")

    def spelled_out_context(self, context: Dict[str, str], entity_id: str = "") -> Dict[str, str]:
        """A copy of ``context`` with the technical fields written as words."""
        spelled = dict(context)
        for field in self.SPELLED_OUT_FIELDS:
            if spelled.get(field):
                spelled[field] = self.spell_out(field, spelled[field], entity_id)
        return spelled

    def spell_out(self, field: str, value: str, entity_id: str = "") -> str:
        """Turn a technical value into a word for a name: button -> Button.

        Home Assistant translates its domains and device classes; where it has
        no word, the slug is read as one. Entity IDs keep the raw value.
        """
        if not value:
            return value
        domain = entity_id.partition(".")[0]
        if self.ha_translations:
            if field == "device_class" and domain:
                supplied = self.ha_translations.device_class_name(domain, value, self.language)
                if supplied:
                    return supplied
            if field == "domain":
                supplied = self.ha_translations.domain_name(value, self.language)
                if supplied:
                    return supplied
        return normalize_display(value.replace("_", " "), DEFAULT_CASE)

    def _translate_entity_name(self, name: str, entity_id: str, registry: Optional[Dict[str, Any]] = None) -> str:
        """Return the user's wording for a supplied name (see _resolve_supplied_name)."""
        return self._resolve_supplied_name(name, entity_id, registry or {})["value"]

    def _base_entity_name(
        self,
        entity_id: str,
        registry: Dict[str, Any],
        state: Dict[str, Any],
        override: Optional[Dict[str, Any]],
        device_class: str,
        prefixes: Tuple[str, ...],
        context: Optional[Dict[str, str]] = None,
    ) -> str:
        """Return the entity-specific name supplied by Home Assistant."""
        resolution = self._resolve_base_entity_name(
            entity_id, registry, state, override, device_class, prefixes, context
        )
        # A bracket that is the only thing telling two entities apart is kept
        # here, where every answer comes past, rather than at each return of
        # the resolver. Two of them did not, and an entity this add-on had
        # already renamed once lost what named it: devolo's three uplink
        # sensors all read "PLC-Uplink PHY-Rate", so two of them were numbered
        # away - while the same three on a device never renamed kept their
        # peer.
        resolution = self._with_discriminator(resolution, entity_id, registry, prefixes)
        self.last_resolutions[entity_id] = resolution
        return resolution["value"]

    def _resolve_base_entity_name(
        self,
        entity_id: str,
        registry: Dict[str, Any],
        state: Dict[str, Any],
        override: Optional[Dict[str, Any]],
        device_class: str,
        prefixes: Tuple[str, ...],
        context: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Like _base_entity_name, but says where the value came from."""

        def plain(value: str, won_by: str) -> Dict[str, Any]:
            return {
                "value": value,
                "won_by": won_by,
                "rule_id": None,
                "matched_on": None,
                "input": value,
                "normalized": False,
                "platform": registry.get("platform") or None,
                "candidates": [{"won_by": won_by, "value": value}],
            }

        if override and override.get("keep_original"):
            # Somebody asked for this entity to be left alone: whatever the
            # integration supplies stays, and no rule gets to say otherwise.
            supplied = next(
                (candidate for candidate in (registry.get("original_name"), state.get("original_name")) if candidate),
                "",
            )
            return plain(self._without_device_prefix(supplied, prefixes) or supplied, "ignored")

        # A rule written for this one entity answers whatever the integration
        # supplies: the user looked at this entity and said what it is called.
        # It is the narrowest filter there is, so nothing else gets a say.
        rules = getattr(self.type_mappings, "rules", None) if self.type_mappings else None
        entity_rule = rules.for_entity(registry.get("id") or "", self.language) if rules is not None else None
        if entity_rule is not None:
            resolution = plain(entity_rule["targets"][self.language], "rule:user")
            resolution["rule_id"] = entity_rule["id"]
            resolution["matched_on"] = rules.why(entity_rule)
            return resolution

        override_name = override.get("name") if override else None
        # Not "if override_name": an exception saying the entity has no type
        # part of its own is an answer, and skipping it had the next run
        # propose the same rename again, run after run.
        if override_name is not None:
            # An exception is the user's own wording and stays as typed — unless
            # it is a bare type key such as "cover", which older versions stored
            # and which the built-in defaults know how to say.
            value = override_name
            if (
                override_name
                and self.type_mappings
                and canon(override_name) in self.type_mappings.system_mappings.get("device_class", {})
            ):
                value = self.type_mappings.get_translation(canon(override_name), self.language)
            return plain(value, "override")

        # A name this add-on wrote was noted along with the type part it was
        # built from. Where the note is there and still matches what the
        # registry holds, that type part is the answer, and a second run
        # changes nothing by construction.
        #
        # It comes before the name the integration supplies because that one
        # can carry the device name of the day the entity was created - helpers
        # built in the interface are named that way. Stripping the device name
        # off it works only until the device is renamed; afterwards the old one
        # sits in the middle of every proposal. The note does not go stale that
        # way, and rules still have their say on what it holds.
        # Read once, and the type part taken out of it: asked twice, every
        # entity with a note paid for two lookups on the path a rename of a
        # hundred entities walks a hundred times.
        note = self._our_note(registry)
        remembered = note.get("base_entity") if note else None
        remembered = remembered if isinstance(remembered, str) else None
        if note is not None:
            # A note from before the type part was kept holds nothing to go by,
            # but a name of ours was rendered by our own templates, so unwinding
            # it gives that part back.
            unwound = self._strip_applied_entity_name(self._written_name(registry), prefixes, context)
            # An empty note is an answer of its own: the name is area and device
            # and ends there. Notes from before the type part was kept said the
            # same for every entity, and they no longer reach here - loading the
            # state file turns their empty type part into "nothing recorded"
            # (see NamingState._forget_empty_type_parts_of_version_one), so the
            # note that is empty here is one somebody meant.
            noted = remembered is not None
            written = remembered if noted else unwound
            # The endpoint number is put back at the end (see _endpoint_number),
            # so the rules see the word alone - whether an earlier run wrote it
            # as Matter's "(1)", as a plain "1", or not at all.
            written = self._without_endpoint_number(written, registry, ours=True)
            supplied = self._without_endpoint_number(self._supplied_type(registry, state, prefixes), registry)
            # Which of the two is the type part and which is already the
            # answer? Put the supplied name through the rules: if that is
            # what the note says, the supplied one was the input and stays
            # it, so a rule the user edits still reaches here - including
            # where an older note recorded the rendered word instead of the
            # one that went in. If it says something else, the supplied name
            # has gone stale - it froze a device name that has since changed
            # - and the note is all that is left of the truth.
            through_rules = self._resolve_supplied_name(supplied, entity_id, registry) if supplied else None
            # The note as stored is weighed first: only one that does not
            # answer can be one noted with the device in front of it.
            correction = None
            if noted and written and not (through_rules and canon(through_rules["value"]) == canon(written)):
                cleaned = self._without_the_device_in_front(written, note.get("applied_name") or "", registry)
                if cleaned != written:
                    correction = written = cleaned
            if through_rules and written and canon(through_rules["value"]) == canon(written):
                # The supplied word is what went in; it is what the note keeps.
                correction = supplied if canon(supplied) != canon(written) else correction
            # Write the correction back, or it would have to be worked out
            # again on every read - and the moment the user edits the rule it
            # can no longer be worked out at all, because the two words stop
            # agreeing.
            if correction is not None and self.naming_state is not None and not self.reading_only:
                self.naming_state.resupply(registry.get("id") or "", correction)
                logger.info("Corrected the noted type part of %s to %r", entity_id, correction)
            if not written:
                # A rule the user wrote still has its say - it can key on the
                # translation key or the device class, neither of which needs a
                # word to go by. What must not answer here is Home Assistant's
                # own lookup: it would name the device class and put a word back
                # into a name that has none (see _resolve_supplied_name).
                return self._resolve_supplied_name(
                    "", entity_id, registry, won_by="original" if noted else "legacy_parse"
                )
            if through_rules and canon(through_rules["value"]) == canon(written):
                return self._with_endpoint_number(through_rules, registry)
            resolution = self._resolve_supplied_name(
                written, entity_id, registry, won_by="original" if noted else "legacy_parse"
            )
            return self._with_endpoint_number(resolution, registry)

        native = (registry.get("original_name"), state.get("original_name"))
        standing_won = False
        name = next((candidate for candidate in native if candidate), None)
        if name:
            name = self._without_device_prefix(name, prefixes) or None
        # A name already on the entity that says everything the supplied one
        # says and more is the better answer, whoever wrote it. Miele calls two
        # fridge sensors "Temperatur" and "Temperaturzone 2"; the names on them
        # say "Temperatur Kuehlzone" and "Temperaturzone Gefrierzone", and only
        # those tell the two apart. Proposing the supplied name would throw the
        # zone away and leave a bare counter behind.
        if name:
            standing = self._strip_applied_entity_name(self._written_name(registry), prefixes, context)
            # Only where the area and device were really taken off: unwinding
            # answers with the whole name when it does not recognise the
            # template, and that name still carries them - taking it as the
            # type part would render them a second time.
            # And a supplied name that is the standing one with words in front
            # of it froze a hierarchy this entity has left: a socket moved from
            # the utility room to the kitchen still supplies "Kammer
            # Lueftungsanlage Steckdose Energie" while it is called "Kuehle
            # Kuehlschrank Steckdose Energie", and proposing the supplied one
            # renders the old room and device inside the new ones.
            if standing and not self._carries_prefix(standing, prefixes):
                if self._says_more(standing, name) or self._only_puts_something_in_front(name, standing):
                    name = standing
                    standing_won = True
        # The number goes before anything decides the name, so a rule and a name
        # from Home Assistant both cover every endpoint; it comes back after.
        # A standing name that wins is somebody's own wording and gets no number
        # added - unless it ended in the endpoint number already, as a name an
        # earlier run of this add-on wrote does.
        keeps_its_wording = False
        if name:
            bare = self._without_endpoint_number(name, registry)
            keeps_its_wording = standing_won and bare == name
            name = bare
        # A host name or a hardware address identifies the machine, not what the
        # entity is; the sources below know better than "WAP-001-230.h01.lh.lan".
        unnamed = name is not None and self.is_identifier(name)
        if unnamed:
            name = None
        if name is not None:
            resolution = self._resolve_supplied_name(name, entity_id, registry)
            return resolution if keeps_its_wording else self._with_endpoint_number(resolution, registry)

        # ``name`` fields may hold a name this add-on wrote on a previous run.
        # Unwind the entity template before reusing them, otherwise each run
        # prepends the hierarchy again and the name grows without bound.
        applied = next(
            (candidate for candidate in (self._written_name(registry), state.get("name")) if candidate),
            None,
        )
        if applied is not None:
            # No note, or one that no longer matches: taking the rendered name
            # apart is what is left for everything named before the note
            # existed.
            base = self._strip_applied_entity_name(applied, prefixes, context)
            # Deliberately not "is not None": an empty type part is a name
            # built out of area and device alone, and there is nothing in it to
            # resolve. A main entity is then called like its device (below);
            # anything else takes its type from the state, and from the domain
            # where the state has nothing either.
            if base:
                return self._resolve_supplied_name(base, entity_id, registry, won_by="legacy_parse")

        # Nothing supplied at all - no name, no translation key, no device
        # class - is how Home Assistant marks a device's main entity: it shows
        # the device name alone. The name follows that instead of tacking on
        # the domain ("Abdeckung", "Geräteortung"), which no rule could take
        # off again. What an older integration left in the object id to tell
        # siblings apart is kept. Decided before the state is read, so a
        # preview without one and a rename with one agree; rules still have
        # their say on the empty type part.
        # (Reaching here, the supplied name gave nothing to go by: none, only
        # the device name, or a host name - the same "nothing" for every caller.)
        # A translation key counts only where it gives a name: devolo marks its
        # trackers "device_tracker" and Home Assistant has no word for that,
        # so it shows the device name alone there too.
        if registry.get("device_id") and not self._named_by_translation_key(entity_id, registry) and not device_class:
            words = self._object_id_words(entity_id, registry, prefixes, unnamed)
            if words:
                return plain(words, "fallback")
            return self._resolve_supplied_name("", entity_id, registry, won_by="fallback")

        name = state.get("attributes", {}).get("friendly_name")
        if name is not None:
            name = self._take_prefixes_off(name, prefixes)
            if name and not self.is_identifier(name):
                return plain(name, "original")

            # Integrations without native entity names may expose only the
            # device name. Preserve their existing object-ID suffix.
            words = self._object_id_words(entity_id, registry, prefixes, unnamed)
            return plain(words, "fallback")

        if device_class and self.ha_translations:
            supplied = self.ha_translations.device_class_name(entity_id.partition(".")[0], device_class, self.language)
            if supplied:
                return plain(supplied, "device_class")
        entity_type = self.get_entity_type(entity_id, device_class)
        return plain(entity_type.replace("_", " ").title(), "device_class" if device_class else "fallback")

    def generate_device_name(self, device_id: str) -> str:
        """Generate a configured device name using its first entity for context."""
        entity_id = next(
            (entity_id for entity_id, entity in self.entities.items() if entity.get("device_id") == device_id),
            "",
        )
        if entity_id:
            context = self.spelled_out_context(
                self.build_naming_context(entity_id, self.entities.get(entity_id, {})), entity_id
            )
        else:
            device = self.devices.get(device_id, {})
            area_id = device.get("area_id") or ""
            area = self.areas.get(area_id, {}) if area_id else {}
            floor_id = area.get("floor_id") or ""
            floor = self.floors.get(floor_id, {}) if floor_id else {}
            raw_name = self._device_label(device)
            context = {
                "floor": floor.get("name", ""),
                "floor_id": floor_id,
                "area": area.get("name", ""),
                "area_id": area_id,
                "device": raw_name,
                "device_id": device_id,
                "entity": "",
                "entity_id": "",
                "domain": "",
                "device_class": "",
                "manufacturer": device.get("manufacturer", ""),
                "model": device.get("model", ""),
                "integration": "",
            }
        return self.naming_templates.render("device_name", context)

    def generate_new_entity_id(
        self,
        entity_id: str,
        state_info: Dict[str, Any],
        entity_name: Optional[str] = None,
        pending_device_name: Optional[str] = None,
        pending_area_id: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Generate an entity ID and entity-registry name from active templates.

        ``pending_device_name`` and ``pending_area_id`` are what the panel holds
        but has not applied; see ``build_naming_context``.
        """
        domain = entity_id.split(".", 1)[0]
        context = self.build_naming_context(
            entity_id,
            state_info,
            pending_device_name=pending_device_name,
            pending_area_id=pending_area_id,
        )
        if entity_name is not None:
            context["entity"] = entity_name
        object_id = self.naming_templates.render("entity_id", context, normalize=True)
        entity_name = self.naming_templates.render("entity_name", self.spelled_out_context(context, entity_id))
        if not object_id:
            object_id = entity_id.split(".", 1)[-1]
        return f"{domain}.{object_id}", entity_name

    def calculate_new_entity_name(self, entity_id: str, force_recalculate: bool = False) -> Tuple[str, str]:
        """
        Berechne neuen Entity Namen basierend auf aktuellen Device/Area Daten

        Returns:
            Tuple[new_entity_id, new_friendly_name]
        """
        # Hole Entity aus Registry
        entity = self.entities.get(entity_id, {})
        if not entity:
            return entity_id, entity_id  # Fallback wenn Entity nicht gefunden

        # Calculate new name with current data
        new_id, friendly_name = self.generate_new_entity_id(entity_id, entity)

        return new_id, friendly_name

    def deduplicate_entity_ids(
        self,
        proposals: Sequence[Tuple[str, str, str]],
    ) -> List[Tuple[str, str, str]]:
        """
        Give every proposal an entity ID no other entity holds.

        Several entities of one device often carry the same name from their
        integration — a plug with two energy counters, say — so the template
        renders one ID for all of them. Home Assistant refuses every rename
        after the first, and the proposal returns unchanged on the next run.

        Where several proposals want one ID, every one of them is numbered and
        the counting starts at one: a pair reads _1 and _2, not the plain ID
        and _2. Home Assistant counts the other way, but a list in which the
        first of two carries no number reads as though only the second were a
        duplicate - and an entity the integration already called "(1)" loses
        its one.

        A single proposal keeps the plain ID. It only takes a number when an
        entity outside this batch holds the ID already, and then from two,
        because the one holding it is the unnumbered first.

        The order follows the current entity IDs, so the numbering is the same
        on every run.

        Args:
            proposals: (entity_id, new_entity_id, friendly_name) triples

        Returns:
            The same triples in the same order, with unique new entity IDs
        """
        renaming = {entity_id for entity_id, _, _ in proposals}
        taken = set(self.entities) - renaming

        by_target: Dict[str, List[str]] = defaultdict(list)
        for entity_id, new_entity_id, _ in proposals:
            by_target[new_entity_id].append(entity_id)

        # entity_id -> (id it gets, the number it carries or None)
        assigned: Dict[str, Tuple[str, Optional[int]]] = {}
        peers: Dict[str, str] = {}
        for target, holders in by_target.items():
            domain, _, object_id = target.partition(".")
            # Whoever already owns the target goes first; the rest follow in a
            # stable order rather than in dictionary order.
            ordered = sorted(holders, key=lambda entity_id: (entity_id != target, entity_id))
            several = len(ordered) > 1
            if several:
                # Who the note names: the first of them, and for the first the
                # one after it, since a note pointing at itself says nothing.
                for position, entity_id in enumerate(ordered):
                    peers[entity_id] = ordered[1] if position == 0 else ordered[0]
            number = 1
            for entity_id in ordered:
                if several:
                    # Each of them says which one it is, from the first.
                    candidate = f"{domain}.{object_id}_{number}"
                    while candidate in taken:
                        number += 1
                        candidate = f"{domain}.{object_id}_{number}"
                    carried = number
                    number += 1
                else:
                    candidate = target
                    carried = None
                    suffix = 1
                    while candidate in taken:
                        suffix += 1
                        candidate = f"{domain}.{object_id}_{suffix}"
                        carried = suffix
                taken.add(candidate)
                assigned[entity_id] = (candidate, carried)
                if candidate != target:
                    logger.info("Entity ID %s already taken, using %s for %s", target, candidate, entity_id)

        # Who ends up with the plain id of each target: the entity assigned it,
        # or one that already holds it and is not being renamed.
        holders = {candidate: entity_id for entity_id, (candidate, _) in assigned.items()}

        self.last_numbering = {}
        resolved = []
        for entity_id, new_entity_id, friendly_name in proposals:
            candidate, carried = assigned.get(entity_id, (new_entity_id, None))
            # The friendly name carries the number too, so it matches the ID and
            # tells the two entities apart in the UI.
            if carried and friendly_name:
                friendly_name = f"{friendly_name} {carried}"
            if carried:
                # The number is a way out, not an answer: two entities of one
                # device really do render the same name, and only the user can
                # say what tells them apart.
                self.last_numbering[entity_id] = {
                    "wanted": new_entity_id,
                    "holder": (
                        peers.get(entity_id)
                        or holders.get(new_entity_id)
                        or (new_entity_id if new_entity_id in self.entities else None)
                    ),
                    "suffix": carried,
                }
            resolved.append((entity_id, candidate, friendly_name))
        return resolved

    async def analyze_entities(
        self,
        states: List[Dict],
        skip_reviewed: bool = False,
        show_reviewed: bool = False,
    ) -> Dict[str, Tuple[str, str]]:
        """Analyze all entities and create mapping"""
        # Structure should already be loaded - don't load again!

        proposals: List[Tuple[str, str, str]] = []
        skipped_count = 0

        for state in states:
            entity_id = state["entity_id"]

            # Check if entity has already been processed
            entity_reg = self.entities.get(entity_id, {})
            has_maintained_label = "maintained" in entity_reg.get("labels", [])

            # Filter basierend auf Optionen
            if skip_reviewed and has_maintained_label:
                skipped_count += 1
                continue
            elif show_reviewed and not has_maintained_label:
                continue

            new_entity_id, friendly_name = self.generate_new_entity_id(entity_id, state)

            # ALWAYS include, even if nothing changes
            # The maintained label decides whether it's skipped
            proposals.append((entity_id, new_entity_id, friendly_name))

        if skipped_count > 0:
            logger.info(f"Skipped {skipped_count} entities with maintained label")

        mapping = {}
        for entity_id, new_entity_id, friendly_name in self.deduplicate_entity_ids(proposals):
            mapping[entity_id] = (new_entity_id, friendly_name)
            logger.info(f"Would process: {entity_id} -> {new_entity_id}")

        return mapping

    # === Cascade Update Methods ===

    def update_area_name(self, area_id: str, new_name: str) -> Dict[str, Tuple[str, str]]:
        """
        Update area name and get all affected entity names.

        Uses HierarchyManager for efficient cascade if available.

        Args:
            area_id: The area to update
            new_name: The new display name

        Returns:
            Dict of affected entity_id -> (new_entity_id, friendly_name)
        """
        if self.hierarchy_manager:
            # Use hierarchy manager for efficient cascade
            affected = self.hierarchy_manager.update_area_name(area_id, new_name)
            # Convert registry_id keys to entity_id keys
            return {
                self.hierarchy_manager.entities[rid].id: names
                for rid, names in affected.items()
                if rid in self.hierarchy_manager.entities
            }

        # No hierarchy manager - areas are renamed via HA API directly
        return {}

    def update_device_name(self, device_id: str, new_name: str) -> Dict[str, Tuple[str, str]]:
        """
        Update device name and get all affected entity names.

        Uses HierarchyManager for efficient cascade if available.

        Args:
            device_id: The device to update
            new_name: The new base name

        Returns:
            Dict of affected entity_id -> (new_entity_id, friendly_name)
        """
        if self.hierarchy_manager:
            # Use hierarchy manager for efficient cascade
            affected = self.hierarchy_manager.update_device_name(device_id, new_name)
            # Convert registry_id keys to entity_id keys
            return {
                self.hierarchy_manager.entities[rid].id: names
                for rid, names in affected.items()
                if rid in self.hierarchy_manager.entities
            }

        # No hierarchy manager - devices are renamed via HA API directly
        return {}

    def update_entity_name(self, registry_id: str, new_name: str, learn_mapping: bool = False) -> Tuple[str, str]:
        """
        Update entity base name.

        Args:
            registry_id: The entity registry ID
            new_name: The new base name
            learn_mapping: If True, also learn this as a type mapping

        Returns:
            Tuple of (new_entity_id, friendly_name)
        """
        # If learning is enabled and we have type_mappings
        if learn_mapping and self.type_mappings:
            # Find the entity to get its device_class
            entity = None
            for eid, edata in self.entities.items():
                if edata.get("id") == registry_id:
                    entity = edata
                    break

            if entity:
                device_class = entity.get("device_class") or entity.get("original_device_class")
                if device_class:
                    self.type_mappings.set_user_mapping(device_class, new_name)
                    logger.info(f"Learned type mapping: {device_class} -> {new_name}")

        if self.hierarchy_manager:
            return self.hierarchy_manager.update_entity_name(registry_id, new_name)

        # Fallback: Just save the override
        self.naming_overrides.set_entity_override(registry_id, new_name)
        return ("", "")

    # === Type Mapping Methods ===

    def set_language(self, language: str) -> None:
        """Set the language for type translations."""
        self.language = language
        logger.info(f"Language set to: {language}")

    def get_type_suggestion(self, entity_id: str, device_class: Optional[str] = None) -> str:
        """
        Get a translated type suggestion for an entity.

        Checks user mappings first, then system defaults.

        Args:
            entity_id: The entity ID
            device_class: Optional device class

        Returns:
            Translated type suggestion
        """
        return self.get_entity_type(entity_id, device_class, self.language)

    def learn_type_mapping(self, type_key: str, translation: str) -> None:
        """
        Learn a user's preferred translation for a type key.

        Args:
            type_key: The type key (e.g., "battery")
            translation: The user's preferred translation (e.g., "Batterieladung")
        """
        if self.type_mappings:
            self.type_mappings.set_user_mapping(type_key, translation)

    def get_all_type_mappings(self) -> List[Dict[str, Any]]:
        """
        Get all known type mappings with user overrides.

        Returns:
            List of type info dicts with key, system_default, user_mapping
        """
        if self.type_mappings:
            return self.type_mappings.get_all_known_types(self.language)
        return []

    def get_hierarchy_info(self, entity_id: str) -> Dict[str, Any]:
        """
        Get hierarchy information for an entity.

        Args:
            entity_id: The entity ID

        Returns:
            Dict with area, device, entity info
        """
        if self.hierarchy_manager:
            # Find registry_id from entity_id
            entity = self.hierarchy_manager.get_entity_by_id(entity_id)
            if entity:
                return self.hierarchy_manager.get_hierarchy_for_entity(entity.registry_id)
        return {}
