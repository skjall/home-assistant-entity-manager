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


class Translations:
    """Home Assistant's words for translation keys: "shade" has one, "device_tracker" none."""

    @staticmethod
    def translation_key_name(platform, domain, key, language):
        return {"shade": "Rollladen"}.get(key)

    @staticmethod
    def names_the_key(platform, domain, key, language):
        return key == "shade"

    @staticmethod
    def device_class_name(domain, device_class, language):
        return None

    @staticmethod
    def name_for_key(key, language):
        return None


def test_a_translation_key_with_a_name_still_names_the_type(restructurer):
    """Something supplied is not nothing: the integration said what the entity is."""
    restructurer.ha_translations = Translations()
    restructurer.entities["cover.buro_rechte_jalousie"]["translation_key"] = "shade"

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"] != ""


def test_a_translation_key_without_a_name_counts_as_nothing(restructurer):
    """devolo marks its trackers "device_tracker"; Home Assistant shows the device name alone."""
    restructurer.ha_translations = Translations()
    restructurer.entities["cover.buro_rechte_jalousie"]["translation_key"] = "device_tracker"

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"] == ""


def test_a_rename_with_the_live_state_agrees_with_the_preview(restructurer):
    """The rename passes Home Assistant's state, the preview does not; both say the same."""
    state = {"attributes": {"friendly_name": "Büro Rechte Jalousie"}}

    with_state = restructurer.build_naming_context("cover.buro_rechte_jalousie", state)["entity"]
    without = restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"]

    assert with_state == without == ""


def test_the_domain_left_in_the_id_by_an_earlier_rename_is_no_type(restructurer):
    """Renamed once to "…_abdeckung", the id handed the word back on every run."""
    entry = restructurer.entities.pop("cover.buro_rechte_jalousie")
    restructurer.entities["cover.buro_rechte_jalousie_abdeckung"] = {
        **entry,
        "entity_id": "cover.buro_rechte_jalousie_abdeckung",
    }

    context = restructurer.build_naming_context("cover.buro_rechte_jalousie_abdeckung", {})

    assert context["entity"] == ""


def test_what_the_id_tells_siblings_apart_by_is_kept(restructurer):
    entry = restructurer.entities.pop("cover.buro_rechte_jalousie")
    restructurer.entities["cover.buro_rechte_jalousie_lamellen"] = {
        **entry,
        "entity_id": "cover.buro_rechte_jalousie_lamellen",
    }

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie_lamellen", {})["entity"] == "Lamellen"


@pytest.mark.parametrize("supplied", ["Rechte Jalousie", "WAP-001-230.h01.lh.lan"])
def test_a_supplied_name_that_says_nothing_counts_as_none(restructurer, supplied):
    """Only the device name, or a host name: preview and rename agree on the device name alone."""
    restructurer.entities["cover.buro_rechte_jalousie"]["original_name"] = supplied
    state = {"attributes": {"friendly_name": "Büro Rechte Jalousie"}}

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"] == ""
    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", state)["entity"] == ""


def test_the_domain_word_is_known_in_every_language(restructurer):
    assert {"Cover", "Abdeckung"} <= restructurer.type_mappings.wordings("cover")


def test_a_translation_key_of_an_integration_not_loaded_keeps_its_type(restructurer):
    """Not knowing is not "no name": the device name alone is only for what Home Assistant shows so."""
    restructurer.entities["cover.buro_rechte_jalousie"]["translation_key"] = "device_tracker"

    assert restructurer.build_naming_context("cover.buro_rechte_jalousie", {})["entity"] != ""


def test_home_assistant_names_a_key_with_a_placeholder_too():
    """ "Warnung {slot_id}" is a name Home Assistant shows, even if this add-on cannot use the word."""
    from ha_translations import HaTranslations

    translations = HaTranslations()
    translations._component["de"] = {}
    translations._integrations["de"] = {"matter"}
    translations._entity["de"] = {"component.matter.entity.sensor.warning.name": "Warnung {slot_id}"}

    assert translations.names_the_key("matter", "sensor", "warning", "de") is True
    assert translations.names_the_key("matter", "sensor", "device_tracker", "de") is False
    assert translations.names_the_key("devolo_home_network", "sensor", "warning", "de") is None


def test_a_translation_key_without_a_platform_keeps_its_type(restructurer):
    restructurer.ha_translations = Translations()
    entry = restructurer.entities["cover.buro_rechte_jalousie"]
    entry["translation_key"], entry["platform"] = "device_tracker", None
    from ha_translations import HaTranslations

    assert HaTranslations().names_the_key("", "cover", "device_tracker", "de") is None
