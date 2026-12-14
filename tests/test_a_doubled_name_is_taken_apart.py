"""A name Home Assistant shows with the device name twice yields its type part once.

Home Assistant 2026.12 puts the device name in front of every stored name.
Names written whole before that - by this add-on or anyone else - now show it
twice: "Kammer IT Steckdose Kammer IT Steckdose Schalter". An entity that
supplies no name of its own has only that name to take its type part from,
and taking the device name off once left "Kammer IT Steckdose Schalter" as the
type - the proposal rendered the device a second time, and applying it wrote
the doubled name back.
"""

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_state import NamingState
from naming_templates import NamingTemplates
from type_mappings import TypeMappings

DEVICE = "Kammer IT Steckdose"


@pytest.fixture
def restructurer(tmp_path):
    built = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=TypeMappings(user_mappings_path=str(tmp_path / "unused.json")),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
        naming_state=NamingState(str(tmp_path / "naming_state.json")),
    )
    built.reading_only = True
    built.floors = {}
    built.areas = {"kammer": {"area_id": "kammer", "name": "Kammer"}}
    built.devices = {"d": {"id": "d", "name": "Eve Energy 20EBO8301", "name_by_user": DEVICE, "area_id": "kammer"}}
    built.entities = {
        "light.spot": {
            "id": "reg-spot",
            "entity_id": "light.spot",
            "device_id": "d",
            "platform": "mqtt",
            "original_name": None,
            "translation_key": None,
            "name": f"{DEVICE} Licht",
            "next_name_part": "device",
        }
    }
    return built


def doubled_state():
    return {"attributes": {"friendly_name": f"{DEVICE} {DEVICE} Licht"}}


def test_the_type_part_of_a_doubled_name_is_what_follows_both_device_names(restructurer):
    context = restructurer.build_naming_context("light.spot", doubled_state())

    assert context["entity"] == "Licht"


def test_the_proposal_for_a_doubled_name_names_the_device_once(restructurer):
    context = restructurer.build_naming_context("light.spot", doubled_state())
    rendered = restructurer.naming_templates.render("entity_name", context)

    assert rendered.count("Steckdose") == 1, rendered


def test_a_type_part_noted_with_the_device_in_it_loses_it(restructurer):
    """Applied while the bug lasted, the note held "Kammer IT Steckdose Licht" and carried it on."""
    doubled = f"{DEVICE} {DEVICE} Licht"
    restructurer.naming_state.record(
        "reg-spot", applied_name=doubled, applied_entity_id="light.spot", base_entity=f"{DEVICE} Licht"
    )
    assert restructurer._our_note(restructurer.entities["light.spot"]) is not None

    assert restructurer.build_naming_context("light.spot", {})["entity"] == "Licht"


def test_the_cleaned_type_part_is_written_back(restructurer):
    restructurer.reading_only = False
    doubled = f"{DEVICE} {DEVICE} Licht"
    restructurer.naming_state.record(
        "reg-spot", applied_name=doubled, applied_entity_id="light.spot", base_entity=f"{DEVICE} Licht"
    )

    restructurer.build_naming_context("light.spot", {})

    assert restructurer.naming_state.get("reg-spot")["base_entity"] == "Licht"


def test_an_area_at_the_front_of_a_noted_type_part_stays(restructurer):
    """Only the device is doubled by Home Assistant; an area word may be somebody's choice."""
    restructurer.entities["light.spot"]["name"] = "Kammer Licht"
    restructurer.devices["d"]["name_by_user"] = "Steckdose"
    applied = "Steckdose Kammer Licht"
    restructurer.naming_state.record(
        "reg-spot", applied_name=applied, applied_entity_id="light.spot", base_entity="Kammer Licht"
    )
    assert restructurer._our_note(restructurer.entities["light.spot"]) is not None

    assert restructurer.build_naming_context("light.spot", {})["entity"] == "Kammer Licht"


def test_a_type_part_chosen_to_begin_with_the_device_name_stays(restructurer):
    """Not doubled when it was applied: the user meant it."""
    restructurer.entities["light.spot"]["name"] = f"{DEVICE} Zone"
    del restructurer.entities["light.spot"]["next_name_part"]  # an older Home Assistant shows what is stored
    restructurer.naming_state.record(
        "reg-spot", applied_name=f"{DEVICE} Zone", applied_entity_id="light.spot", base_entity=f"{DEVICE} Zone"
    )
    assert restructurer._our_note(restructurer.entities["light.spot"]) is not None

    assert restructurer.build_naming_context("light.spot", {})["entity"] == f"{DEVICE} Zone"


def test_a_noted_type_part_that_is_the_device_name_alone_is_not_emptied(restructurer):
    restructurer.reading_only = False
    restructurer.entities["light.spot"]["name"] = DEVICE
    doubled = f"{DEVICE} {DEVICE}"
    restructurer.naming_state.record(
        "reg-spot", applied_name=doubled, applied_entity_id="light.spot", base_entity=DEVICE
    )

    restructurer.build_naming_context("light.spot", {})

    assert restructurer.naming_state.get("reg-spot")["base_entity"] == DEVICE


def test_only_the_one_doubled_copy_comes_off(restructurer):
    noted = f"{DEVICE} {DEVICE} Licht"
    cleaned = restructurer._without_the_device_in_front(noted, f"{DEVICE} {noted}", restructurer.entities["light.spot"])

    assert cleaned == f"{DEVICE} Licht"


def test_the_integrations_device_name_is_tried_too(restructurer):
    """Doubled under the user's device name, noted under the integration's: each is tried."""
    entry = restructurer.entities["light.spot"]
    applied = f"{DEVICE} {DEVICE} Eve Energy 20EBO8301 Licht"

    assert restructurer._without_the_device_in_front("Eve Energy 20EBO8301 Licht", applied, entry) == (
        "Eve Energy 20EBO8301 Licht"
    )
    applied = "Eve Energy 20EBO8301 Eve Energy 20EBO8301 Licht"
    assert restructurer._without_the_device_in_front("Eve Energy 20EBO8301 Licht", applied, entry) == "Licht"


def test_a_device_name_inside_another_word_is_no_doubling(restructurer):
    restructurer.devices["d"]["name_by_user"] = "RGB"
    entry = restructurer.entities["light.spot"]

    assert restructurer._without_the_device_in_front("RGB Licht", "MaxRGB RGB Licht", entry) == "RGB Licht"
