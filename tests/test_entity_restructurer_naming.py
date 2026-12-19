"""Tests for applying naming templates to Home Assistant registry data."""

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates


class FakeTypeMappings:
    """Small deterministic type-mapping test double."""

    @staticmethod
    def detect_integration(entity_id):
        return "example"

    @staticmethod
    def get_translation(type_key, language, integration, domain):
        return (type_key or domain).replace("_", " ").title()

    @staticmethod
    def find_translation(type_key, language="en", integration=None, domain=None):
        """No mapping covers anything here; names pass through untouched."""
        return None

    @staticmethod
    def wordings(type_key):
        return {type_key.replace("_", " ").title()}


@pytest.fixture
def restructurer(tmp_path):
    result = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=FakeTypeMappings(),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    result.floors = {"ground": {"floor_id": "ground", "name": "Ground floor"}}
    result.areas = {
        "living_room": {
            "area_id": "living_room",
            "name": "Living room",
            "floor_id": "ground",
        }
    }
    result.devices = {
        "device-1": {
            "id": "device-1",
            "name": "Controller",
            "area_id": "living_room",
            "manufacturer": "Acme",
            "model": "Model 1",
        }
    }
    result.entities = {
        "sensor.existing_id": {
            "id": "registry-1",
            "entity_id": "sensor.existing_id",
            "device_id": "device-1",
            "platform": "example",
            "original_name": "Temperature",
            "original_device_class": "temperature",
            "has_entity_name": True,
        }
    }
    return result


@pytest.mark.parametrize(
    ("preset", "expected_id", "expected_entity_name", "expected_device_name"),
    [
        (
            "entity_manager",
            "sensor.living_room_controller_temperature",
            "Living room Controller Temperature",
            "Living room Controller",
        ),
        (
            "home_assistant",
            "sensor.living_room_controller_temperature",
            "Temperature",
            "Controller",
        ),
    ],
)
def test_presets_render_registry_context(
    restructurer,
    preset,
    expected_id,
    expected_entity_name,
    expected_device_name,
):
    restructurer.naming_templates.apply_preset(preset)

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}) == (
        expected_id,
        expected_entity_name,
    )
    assert restructurer.generate_device_name("device-1") == expected_device_name


@pytest.mark.parametrize(
    ("domain", "original_name", "expected_suffix"),
    [
        ("event", "Left action", "left_action"),
        ("event", "Right action", "right_action"),
        ("button", "Restart", "restart"),
        ("update", "Firmware", "firmware"),
    ],
)
def test_home_assistant_preset_preserves_native_entity_names(
    restructurer,
    domain,
    original_name,
    expected_suffix,
):
    restructurer.naming_templates.apply_preset("home_assistant")
    entity_id = f"{domain}.existing_id"
    restructurer.entities = {
        entity_id: {
            "id": f"registry-{domain}-{expected_suffix}",
            "entity_id": entity_id,
            "device_id": "device-1",
            "original_name": original_name,
            "has_entity_name": True,
        }
    }

    assert restructurer.generate_new_entity_id(entity_id, {}) == (
        f"{domain}.living_room_controller_{expected_suffix}",
        original_name,
    )


@pytest.mark.parametrize(
    ("entity_id", "registry", "state", "expected"),
    [
        (
            "switch.old_main",
            {"device_id": "device-1", "original_name": None, "has_entity_name": True},
            {"attributes": {"friendly_name": "Controller"}},
            ("switch.living_room_controller", ""),
        ),
        (
            "binary_sensor.old_standalone",
            {"device_id": None, "original_name": "Everyone is home", "has_entity_name": True},
            {},
            ("binary_sensor.everyone_is_home", "Everyone is home"),
        ),
    ],
)
def test_home_assistant_special_entity_shapes(restructurer, entity_id, registry, state, expected):
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities = {entity_id: {"id": "registry-special", "entity_id": entity_id, **registry}}

    assert restructurer.generate_new_entity_id(entity_id, state) == expected


def test_original_name_is_not_replaced_by_existing_composed_name(restructurer):
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities["sensor.existing_id"]["name"] = "Living room Controller Sensor"

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}) == (
        "sensor.living_room_controller_temperature",
        "Temperature",
    )


def test_composed_state_name_is_reduced_to_entity_name(restructurer):
    restructurer.naming_templates.apply_preset("home_assistant")
    restructurer.entities["sensor.existing_id"].update({"original_name": None, "name": None})

    assert restructurer.generate_new_entity_id(
        "sensor.existing_id",
        {"attributes": {"friendly_name": "Living room Controller Temperature"}},
    ) == ("sensor.living_room_controller_temperature", "Temperature")


def test_device_class_is_last_resort_when_ha_provides_no_name(restructurer):
    restructurer.entities["sensor.existing_id"].update({"original_name": None, "name": None})

    context = restructurer.build_naming_context("sensor.existing_id", {})

    assert context["entity"] == "Temperature"


def test_existing_object_id_preserves_suffix_without_native_name(restructurer):
    """Legacy entities retain their distinct object-ID suffixes."""
    entity_id = "sensor.living_room_controller_energy_consumed"
    restructurer.entities = {
        entity_id: {
            "id": "registry-energy",
            "entity_id": entity_id,
            "device_id": "device-1",
            "original_name": None,
            "name": None,
        }
    }

    context = restructurer.build_naming_context(
        entity_id,
        {"attributes": {"friendly_name": "Living room Controller"}},
    )

    assert context["entity"] == "Energy Consumed"


def test_custom_templates_can_use_floor_and_metadata(restructurer):
    restructurer.naming_templates.set_templates(
        {
            "device_name": "{floor} {manufacturer} {device}",
            "entity_name": "{area} {entity} ({model})",
            "entity_id": "{floor_id} {integration} {device} {entity}",
        }
    )

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}) == (
        "sensor.ground_example_controller_temperature",
        "Living room Temperature (Model 1)",
    )
    assert restructurer.generate_device_name("device-1") == "Ground floor Acme Controller"


def test_entity_area_overrides_device_area(restructurer):
    restructurer.areas["office"] = {"area_id": "office", "name": "Office"}
    restructurer.entities["sensor.existing_id"]["area_id"] = "office"

    context = restructurer.build_naming_context("sensor.existing_id", {})

    assert (context["area_id"], context["area"]) == ("office", "Office")


class FakeRegistryWebSocket:
    """Return generic registry payloads using current HA identifier fields."""

    RESULTS = {
        "config/floor_registry/list": [{"id": "ground", "name": "Ground floor"}],
        "config/area_registry/list": [{"id": "living_room", "name": "Living room", "floor_id": "ground"}],
        "config/device_registry/list": [{"id": "device-1", "name": "Controller", "area_id": "living_room"}],
        "config/entity_registry/list": [
            {
                "id": "registry-1",
                "entity_id": "sensor.controller_temperature",
                "device_id": "device-1",
                "original_name": "Temperature",
            },
            {
                "id": "registry-2",
                "entity_id": "sensor.controller_power",
                "device_id": "device-1",
                "original_name": "Power",
            },
        ],
    }

    # Home Assistant sends the device class with the state, never with the
    # registry list; a disabled entity has no state at all.
    STATES = [
        {
            "entity_id": "sensor.controller_temperature",
            "attributes": {"device_class": "temperature"},
        }
    ]
    REGISTRY_ENTRIES = {"sensor.controller_power": {"original_device_class": "power"}}

    def __init__(self):
        self.message_id = 0
        self.responses = []
        self.asked = []

    async def _send_message(self, message):
        self.message_id += 1
        self.responses.append(
            {
                "id": self.message_id,
                "success": True,
                "result": self.RESULTS[message["type"]],
            }
        )
        return self.message_id

    async def _receive_message(self):
        return self.responses.pop(0)

    async def get_states(self):
        return self.STATES

    async def get_entity_registry_entry(self, entity_id):
        self.asked.append(entity_id)
        return self.REGISTRY_ENTRIES.get(entity_id, {})


@pytest.mark.asyncio
async def test_registry_loader_accepts_current_ha_identifier_fields(restructurer):
    await restructurer.load_structure(FakeRegistryWebSocket())

    context = restructurer.build_naming_context("sensor.controller_temperature", {})

    assert (context["floor"], context["area"]) == ("Ground floor", "Living room")


@pytest.mark.asyncio
async def test_device_class_comes_from_the_state(restructurer):
    """The registry list carries no device class, the state does."""
    await restructurer.load_structure(FakeRegistryWebSocket())

    context = restructurer.build_naming_context("sensor.controller_temperature", {})

    assert context["device_class"] == "temperature"


@pytest.mark.asyncio
async def test_device_class_of_an_entity_without_a_state_is_asked_for(restructurer):
    """A disabled entity has no state; its registry entry is read on its own."""
    ws_client = FakeRegistryWebSocket()

    await restructurer.load_structure(ws_client)
    context = restructurer.build_naming_context("sensor.controller_power", {})

    assert context["device_class"] == "power"
    assert ws_client.asked == ["sensor.controller_power"]


# --- A name typed but not applied -----------------------------------------
#
# The interface writes an area through the moment it is chosen, but a device
# base name waits for its button. What the preview says in between is not idle
# decoration: confirming the entity writes exactly what the preview showed.


def test_a_device_name_typed_but_not_applied_is_what_the_preview_uses(restructurer):
    """Otherwise the answer comes from the name the integration supplied - for a
    UniFi access point its MAC address, which is what one was named after."""
    restructurer.naming_templates.apply_preset("entity_manager")

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}, None, "Access point") == (
        "sensor.living_room_access_point_temperature",
        "Living room Access point Temperature",
    )


def test_the_name_being_typed_is_taken_back_out_of_the_entity_name(restructurer):
    """An integration writes the device's name into every entity's. The one the
    device is about to get has to be stripped as the registry's one would be, or
    the entity reads its device twice."""
    restructurer.naming_templates.apply_preset("entity_manager")
    restructurer.devices["device-1"]["name"] = "00:70:07:24:e6:38"
    restructurer.entities["sensor.existing_id"]["original_name"] = "Bluetooth Proxy Location"

    new_entity_id, new_name = restructurer.generate_new_entity_id("sensor.existing_id", {}, None, "Bluetooth Proxy")

    assert new_entity_id == "sensor.living_room_bluetooth_proxy_location"
    assert new_name == "Living room Bluetooth Proxy Location"


def test_without_a_typed_name_the_registry_still_answers(restructurer):
    """The preview only steps aside where something was actually typed."""
    restructurer.naming_templates.apply_preset("entity_manager")

    assert restructurer.generate_new_entity_id("sensor.existing_id", {}) == (
        "sensor.living_room_controller_temperature",
        "Living room Controller Temperature",
    )


def test_a_name_typed_empty_is_not_the_registry_name(restructurer):
    """Clearing the field asks what the entity would be called without a device
    name at all, which is not the same as not having typed anything."""
    restructurer.naming_templates.apply_preset("entity_manager")

    new_entity_id, _ = restructurer.generate_new_entity_id("sensor.existing_id", {}, None, "")

    assert new_entity_id == "sensor.living_room_temperature"


def test_the_area_the_panel_holds_moves_the_entities_that_follow_the_device(restructurer):
    """A device moving takes the entities with no area of their own."""
    restructurer.areas["bedroom"] = {"area_id": "bedroom", "name": "Bedroom", "floor_id": "ground"}

    context = restructurer.build_naming_context("sensor.existing_id", {}, pending_area_id="bedroom")

    assert context["area"] == "Bedroom"


def test_an_entity_with_an_area_of_its_own_stays_where_it_was_put(restructurer):
    """Home Assistant writes the move onto the device, and that entity keeps its
    own area - a preview that moved it with the device said a name the rename
    would not have written."""
    restructurer.areas["bedroom"] = {"area_id": "bedroom", "name": "Bedroom", "floor_id": "ground"}
    restructurer.areas["bathroom"] = {"area_id": "bathroom", "name": "Bathroom", "floor_id": "ground"}
    restructurer.entities["sensor.existing_id"]["area_id"] = "bathroom"

    context = restructurer.build_naming_context("sensor.existing_id", {}, pending_area_id="bedroom")

    assert context["area"] == "Bathroom"


def test_a_move_takes_the_old_area_out_of_the_name(restructurer):
    """The integration wrote the area into the name, and the move changes it.

    Only the area being asked about was taken off, so the old one stayed in the
    middle: "Bedroom Controller Living room Temperature".
    """
    restructurer.areas["bedroom"] = {"area_id": "bedroom", "name": "Bedroom", "floor_id": "ground"}
    restructurer.entities["sensor.existing_id"]["original_name"] = "Living room Temperature"

    context = restructurer.build_naming_context("sensor.existing_id", {}, pending_area_id="bedroom")

    assert context["area"] == "Bedroom"
    assert context["entity"] == "Temperature"
