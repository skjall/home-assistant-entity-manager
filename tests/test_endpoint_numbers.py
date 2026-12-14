"""Matter's endpoint numbers end a name as a plain number: "Taste 1", not "Taste (1)".

Matter supplies "Taste (1)" and "Taste (2)" for the two buttons of one device.
The number tells them apart and is kept, the brackets are not: a rule carries
a number on without them, and so does this.
"""

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_state import NamingState
from naming_templates import NamingTemplates
from type_mappings import TypeMappings


@pytest.fixture
def state(tmp_path):
    return NamingState(str(tmp_path / "naming_state.json"))


@pytest.fixture
def restructurer(tmp_path, state):
    built = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=TypeMappings(user_mappings_path=str(tmp_path / "unused.json")),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
        naming_state=state,
    )
    built.reading_only = True
    built.floors = {}
    built.areas = {"bad": {"area_id": "bad", "name": "Badezimmer"}}
    built.devices = {"d": {"id": "d", "name": "Button Fertigmachen", "area_id": "bad"}}
    built.entities = {
        f"event.taste_{n}": {
            "id": f"reg-{n}",
            "entity_id": f"event.taste_{n}",
            "device_id": "d",
            "platform": "matter",
            "original_name": f"Taste ({n})",
            "name": None,
        }
        for n in (1, 2)
    }
    return built


def test_siblings_are_numbered_without_brackets(restructurer):
    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == "Taste 1"
    assert restructurer.build_naming_context("event.taste_2", {})["entity"] == "Taste 2"


def test_a_name_written_with_brackets_loses_them_on_the_next_run(restructurer, state):
    """The note holds "Taste (1)" from before; the number stays, the brackets go."""
    applied = "Badezimmer Button Fertigmachen Taste (1)"
    restructurer.entities["event.taste_1"]["name"] = applied
    state.record("reg-1", applied_name=applied, applied_entity_id="event.taste_1", base_entity="Taste (1)")
    assert restructurer._our_note(restructurer.entities["event.taste_1"]) is not None

    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == "Taste 1"


@pytest.mark.parametrize(
    "applied, noted",
    [
        ("Badezimmer Button Fertigmachen Taste (1)", "Taste"),  # what the code notes: the word that went in
        ("Badezimmer Button Fertigmachen Taste 1", "Taste"),
        ("Badezimmer Button Fertigmachen Taste 1", "Taste 1"),
        ("Badezimmer Button Fertigmachen Taste 1", None),  # an old note, unwound from the name
        ("Badezimmer Button Fertigmachen Taste (1)", None),
    ],
)
def test_every_note_keeps_the_number_plain(restructurer, state, applied, noted):
    restructurer.entities["event.taste_1"]["name"] = applied
    state.record("reg-1", applied_name=applied, applied_entity_id="event.taste_1", base_entity=noted)

    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == "Taste 1"


def test_a_lone_endpoint_keeps_a_number_that_is_part_of_its_name(restructurer):
    """Only Matter's bracketed number goes where nothing needs telling apart."""
    del restructurer.entities["event.taste_2"]
    restructurer.entities["event.taste_1"]["original_name"] = "Kanal 3 (1)"

    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == "Kanal 3"


@pytest.mark.parametrize(
    "standing, expected",
    [
        ("Taste Links", "Taste Links"),
        ("Badezimmer Button Fertigmachen Taste Links", "Taste Links"),
        ("Taste (1) Links", "Taste (1) Links"),
    ],
)
def test_a_name_somebody_wrote_gets_no_number_added(restructurer, standing, expected):
    """Their wording already tells the buttons apart."""
    restructurer.entities["event.taste_1"]["name"] = standing

    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == expected


def test_a_number_a_rule_writes_is_left_as_written(restructurer):
    """A lone endpoint: Matter's "(1)" on the supplied name goes, a "(1)" in the rule's target stays."""
    del restructurer.entities["event.taste_2"]
    resolution = restructurer._with_endpoint_number({"value": "Licht (1)"}, restructurer.entities["event.taste_1"])

    assert resolution["value"] == "Licht (1)"


def test_a_rule_target_ending_in_the_bracketed_number_gets_no_second_one(restructurer):
    resolution = restructurer._with_endpoint_number({"value": "Licht (1)"}, restructurer.entities["event.taste_1"])

    assert resolution["value"] == "Licht (1)"


def test_a_noted_number_goes_once_the_sibling_is_gone(restructurer, state):
    applied = "Badezimmer Button Fertigmachen Taste 1"
    restructurer.entities["event.taste_1"]["name"] = applied
    state.record("reg-1", applied_name=applied, applied_entity_id="event.taste_1", base_entity="Taste 1")
    del restructurer.entities["event.taste_2"]

    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == "Taste"


def test_a_bracket_from_another_integration_is_no_sibling(restructurer):
    restructurer.entities["event.taste_2"]["platform"] = "zwave_js"

    assert restructurer.build_naming_context("event.taste_1", {})["entity"] == "Taste"
