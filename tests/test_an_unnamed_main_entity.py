"""An entity its integration names nothing is called like its device.

Home Assistant shows such a main entity under the device name alone. Tacking
the domain on ("Büro Rechte Jalousie Abdeckung") added a word nobody chose, and
no rule could take it off again: a rule needs a target.
"""

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_templates import NamingTemplates
from type_mappings import TypeMappings


@pytest.fixture
def restructurer(tmp_path):
    built = EntityRestructurer(
        client=object(),
        naming_overrides=NamingOverrides(str(tmp_path / "overrides.json")),
        type_mappings=TypeMappings(user_mappings_path=str(tmp_path / "unused.json")),
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    built.reading_only = True
    built.floors = {}
    built.areas = {"buro": {"area_id": "buro", "name": "Büro"}}
    built.devices = {"d": {"id": "d", "name": "Rechte Jalousie", "area_id": "buro"}}
    built.entities = {
        "cover.buro_rechte_jalousie": {
            "id": "reg-cover",
            "entity_id": "cover.buro_rechte_jalousie",
            "device_id": "d",
            "platform": "matter",
            "original_name": None,
            "translation_key": None,
            "name": None,
        }
    }
    return built


def test_a_main_entity_is_called_like_its_device(restructurer):
    context = restructurer.build_naming_context("cover.buro_rechte_jalousie", {})
    rendered = restructurer.naming_templates.render("entity_name", context)

    assert context["entity"] == ""
    assert rendered == "Büro Rechte Jalousie"


def test_an_entity_without_a_device_still_says_what_it_is(restructurer):
    restructurer.entities["cover.buro_rechte_jalousie"]["device_id"] = None

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"] != ""


def test_a_translation_key_still_names_the_type(restructurer):
    """Something supplied is not nothing: the integration said what the entity is."""
    restructurer.entities["cover.buro_rechte_jalousie"]["translation_key"] = "shade"

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"] != ""
