"""API tests for type rules: learning, listing, previewing and the hierarchy contract."""

import pytest

from entity_restructurer import EntityRestructurer
from naming_overrides import NamingOverrides
from naming_rules import NamingRules
from naming_templates import NamingTemplates
import routes_entities
import routes_naming
from type_mappings import DEFAULT_SYSTEM_MAPPINGS, TypeMappings
import web_ui


@pytest.fixture
def client(tmp_path, monkeypatch):
    rules = NamingRules(
        str(tmp_path / "naming_rules.json"),
        device_class_keys=DEFAULT_SYSTEM_MAPPINGS["device_class"].keys(),
        default_language="de",
    )
    mappings = TypeMappings(user_mappings_path=str(tmp_path / "unused.json"), rules=rules)
    overrides = NamingOverrides(str(tmp_path / "overrides.json"))
    restructurer = EntityRestructurer(
        client=object(),
        naming_overrides=overrides,
        type_mappings=mappings,
        naming_templates=NamingTemplates(str(tmp_path / "templates.json")),
    )
    restructurer.floors = {}
    restructurer.areas = {"k": {"area_id": "k", "name": "Küche"}}
    restructurer.devices = {"d": {"id": "d", "name": "Deckenleuchte", "area_id": "k"}}
    restructurer.entities = {
        "number.a_effect_speed": {
            "id": "reg-a",
            "entity_id": "number.a_effect_speed",
            "device_id": "d",
            "platform": "mqtt",
            "original_name": "Effect speed",
            "has_entity_name": True,
        },
        "number.b_effect_speed": {
            "id": "reg-b",
            "entity_id": "number.b_effect_speed",
            "device_id": "d",
            "platform": "mqtt",
            "original_name": "effect_speed",
            "has_entity_name": True,
        },
    }
    monkeypatch.setitem(web_ui.renamer_state, "naming_rules", rules)
    monkeypatch.setitem(web_ui.renamer_state, "type_mappings", mappings)
    monkeypatch.setitem(web_ui.renamer_state, "naming_overrides", overrides)
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", restructurer)
    web_ui.app.config["TESTING"] = True
    return web_ui.app.test_client()


def test_learn_derives_the_key_server_side(client):
    response = client.post(
        "/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Effektgeschwindigkeit"}
    )

    assert response.status_code == 200
    rule = response.get_json()["rule"]
    assert rule["match"] == {"kind": "name", "value": "effect_speed"}
    assert rule["filters"] == []
    assert rule["targets"] == {"de": "Effektgeschwindigkeit"}
    # Both spellings of the supplied name are covered by the one rule.
    assert rule["affected"] == 2


def test_learn_anchors_on_the_device_class_when_the_name_holds_the_device(client):
    """ "Tomate air humidity" names the device too; only the class is shared."""
    restructurer = web_ui.renamer_state["restructurer"]
    restructurer.entities["sensor.balkon_tomate_luftfeuchtigkeit"] = {
        "id": "reg-plant",
        "entity_id": "sensor.balkon_tomate_luftfeuchtigkeit",
        "device_id": "d",
        "platform": "plant",
        "original_name": "Tomate air humidity",
        "device_class": "humidity",
        "has_entity_name": False,
    }

    response = client.post(
        "/api/naming/learn",
        json={"entity_id": "sensor.balkon_tomate_luftfeuchtigkeit", "value": "Luftfeuchtigkeit"},
    )

    match = response.get_json()["rule"]["match"]
    assert match["kind"] == "device_class"
    assert match["value"] == "humidity"


def test_learn_keeps_the_name_when_the_entity_names_itself(client):
    """A native entity name stands for the type alone and stays the anchor."""
    restructurer = web_ui.renamer_state["restructurer"]
    restructurer.entities["number.a_effect_speed"]["device_class"] = "humidity"

    response = client.post(
        "/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Effektgeschwindigkeit"}
    )

    assert response.get_json()["rule"]["match"]["kind"] == "name"


def test_learn_scoped_to_integration(client):
    response = client.post(
        "/api/naming/learn",
        json={"entity_id": "number.a_effect_speed", "value": "Effekt-Tempo", "scope": "integration"},
    )

    assert response.get_json()["rule"]["filters"] == [{"integration": "mqtt"}]


def test_preview_uses_rule_and_reports_provenance(client):
    client.post("/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Effektgeschwindigkeit"})

    response = client.post("/api/naming/preview", json={"entity_id": "number.b_effect_speed"})

    body = response.get_json()
    assert body["rendered"]["entity_name"] == "Küche Deckenleuchte Effektgeschwindigkeit"
    assert body["resolution"]["won_by"] == "rule:user"


def test_preview_with_replacement_type(client):
    response = client.post("/api/naming/preview", json={"entity_id": "number.a_effect_speed", "type_value": "Tempo"})

    assert response.get_json()["rendered"]["entity_id"] == "number.kuche_deckenleuchte_tempo"


def test_preview_takes_the_area_being_picked(client):
    """An area is picked in the panel and written when the change is applied,
    so until then the registry still has the one the device is leaving."""
    restructurer = web_ui.renamer_state["restructurer"]
    restructurer.areas["b"] = {"area_id": "b", "name": "Bad"}

    response = client.post(
        "/api/naming/preview",
        json={"entity_id": "number.a_effect_speed", "type_value": "Tempo", "area_id": "b"},
    )

    assert response.get_json()["rendered"]["entity_id"] == "number.bad_deckenleuchte_tempo"


def test_preview_with_the_area_picked_away_has_none(client):
    """An empty area is one picked away, which is not the same as none sent."""
    response = client.post(
        "/api/naming/preview",
        json={"entity_id": "number.a_effect_speed", "type_value": "Tempo", "area_id": ""},
    )

    assert response.get_json()["rendered"]["entity_id"] == "number.deckenleuchte_tempo"


def test_preview_without_an_area_keeps_the_stored_one(client):
    response = client.post("/api/naming/preview", json={"entity_id": "number.a_effect_speed", "type_value": "Tempo"})

    assert response.get_json()["rendered"]["entity_id"] == "number.kuche_deckenleuchte_tempo"


def test_preview_takes_the_device_name_being_typed(client):
    """The interface writes an area through at once but holds a device base name
    until its button. Without it the answer comes from the registry, which for a
    UniFi access point is its MAC address - and the answer is what a confirmed
    rename writes."""
    response = client.post(
        "/api/naming/preview",
        json={"entity_id": "number.a_effect_speed", "type_value": "Tempo", "device_name": "Deckenlampe"},
    )

    assert response.get_json()["rendered"]["entity_id"] == "number.kuche_deckenlampe_tempo"


def test_preview_without_a_device_name_still_reads_the_registry(client):
    """Only a name actually typed steps in front of the stored one."""
    response = client.post("/api/naming/preview", json={"entity_id": "number.a_effect_speed", "type_value": "Tempo"})

    assert response.get_json()["rendered"]["entity_id"] == "number.kuche_deckenleuchte_tempo"


def test_rules_list_delete_and_settings(client):
    client.post("/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Effektgeschwindigkeit"})
    listed = client.get("/api/naming/rules").get_json()
    assert listed["language"] == "de"
    assert len(listed["rules"]) == 1 and listed["rules"][0]["affected"] == 2
    # Only what this home can use: the number domain is here, a battery is not.
    assert any(entry["key"] == "number" for entry in listed["system"])
    assert not any(entry["key"] == "battery" for entry in listed["system"])

    rule_id = listed["rules"][0]["id"]
    updated = client.put(f"/api/naming/rules/{rule_id}", json={"targets": {"de": "Tempo"}}).get_json()["rule"]
    assert updated["targets"]["de"] == "Tempo"

    assert client.delete(f"/api/naming/rules/{rule_id}").status_code == 200
    assert client.get("/api/naming/rules").get_json()["rules"] == []

    assert client.put("/api/naming/settings", json={"language": "en"}).get_json()["language"] == "en"


def test_originals_are_grouped_by_canonical_key(client):
    originals = client.get("/api/naming/originals?q=effect").get_json()["originals"]

    assert originals == [
        {
            "key": "effect_speed",
            "example": "Effect speed",
            "translation_key": None,
            "count": 2,
            "integrations": ["mqtt"],
        }
    ]


def test_legacy_learn_endpoint_still_creates_a_rule(client):
    response = client.post("/api/learn_mapping", json={"type_key": "Factory reset", "translation": "Zurücksetzen"})

    assert response.status_code == 200
    rules = client.get("/api/naming/rules").get_json()["rules"]
    assert rules[0]["match"]["value"] == "factory_reset"


def _add_door_sensors(restructurer):
    for registry_id, platform in (("reg-c", "matter"), ("reg-d", "matter"), ("reg-e", "miele")):
        entity_id = f"binary_sensor.{registry_id}_tur"
        restructurer.entities[entity_id] = {
            "id": registry_id,
            "entity_id": entity_id,
            "device_id": "d",
            "platform": platform,
            "original_name": "Tür",
            "has_entity_name": True,
        }


def test_counts_separate_a_type_by_integration(client):
    """ "Tür" from Matter is a contact sensor, from Miele a fridge door; the counts tell them apart."""
    restructurer = web_ui.renamer_state["restructurer"]
    _add_door_sensors(restructurer)

    per_type = routes_naming.type_key_counts(restructurer)
    per_integration = routes_naming.type_key_integration_counts(restructurer)

    assert per_type["name:tuer"] == 3
    assert per_integration[("name:tuer", "matter")] == 2
    assert per_integration[("name:tuer", "miele")] == 1


def test_learning_for_one_integration_leaves_the_others_alone(client):
    restructurer = web_ui.renamer_state["restructurer"]
    _add_door_sensors(restructurer)

    response = client.post(
        "/api/naming/learn",
        json={"entity_id": "binary_sensor.reg-c_tur", "value": "Zustand", "scope": "integration"},
    )

    assert response.status_code == 200
    assert response.get_json()["rule"]["filters"] == [{"integration": "matter"}]
    assert response.get_json()["rule"]["affected"] == 2
    restructurer.build_naming_context("binary_sensor.reg-c_tur", restructurer.entities["binary_sensor.reg-c_tur"])
    assert restructurer.last_resolutions["binary_sensor.reg-c_tur"]["value"] == "Zustand"
    restructurer.build_naming_context("binary_sensor.reg-e_tur", restructurer.entities["binary_sensor.reg-e_tur"])
    assert restructurer.last_resolutions["binary_sensor.reg-e_tur"]["value"] == "Tür"


def test_learning_for_one_model_leaves_the_other_models_alone(client):
    restructurer = web_ui.renamer_state["restructurer"]
    restructurer.devices = {
        "d": {"id": "d", "name": "Deckenleuchte", "area_id": "k", "model": "MYGGBETT door/window sensor"},
        "e": {"id": "e", "name": "Kühlschrank", "area_id": "k", "model": "Fridge freezer"},
    }
    for registry_id, device_id, platform in (("reg-c", "d", "matter"), ("reg-e", "e", "miele")):
        entity_id = f"binary_sensor.{registry_id}_tur"
        restructurer.entities[entity_id] = {
            "id": registry_id,
            "entity_id": entity_id,
            "device_id": device_id,
            "platform": platform,
            "original_name": "Tür",
            "has_entity_name": True,
        }

    response = client.post(
        "/api/naming/learn",
        json={"entity_id": "binary_sensor.reg-c_tur", "value": "Zustand", "scope": "model"},
    )

    assert response.status_code == 200
    assert response.get_json()["rule"]["filters"] == [{"integration": "matter", "model": "MYGGBETT door/window sensor"}]
    assert response.get_json()["rule"]["affected"] == 1
    assert routes_naming.type_key_model_counts(restructurer)[("name:tuer", "MYGGBETT door/window sensor")] == 1


@pytest.mark.parametrize(
    "path, section, expected_base",
    [
        ("/settings/naming", "naming", "../"),
        ("/settings/rules", "rules", "../"),
        ("/settings/system", "system", "../"),
        ("/settings/does-not-exist", "naming", "../"),
    ],
)
def test_settings_sections_are_their_own_addresses(client, path, section, expected_base):
    """Each section reloads on its own URL, and says where the app root is."""
    response = client.get(path)
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert f'<base href="{expected_base}">' in body
    assert f"section: '{section}'" in body


def test_bare_settings_goes_to_the_first_section(client):
    """One depth for every section keeps relative asset and API paths valid."""
    response = client.get("/settings")

    assert response.status_code == 302
    assert response.headers["Location"] == "settings/naming"


def test_reach_is_unknown_while_no_entities_can_be_loaded(client, monkeypatch):
    """Zero would brand every rule as useless right after a start; unknown is the truth."""
    restructurer = web_ui.renamer_state["restructurer"]
    client.post("/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Effektgeschwindigkeit"})
    restructurer.entities = {}

    async def no_registry():
        return None

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", no_registry)
    rules = client.get("/api/naming/rules").get_json()["rules"]

    assert rules and all(rule["affected"] is None for rule in rules)


def test_counting_asks_the_naming_rather_than_the_rules(client):
    """The count is what the naming decides, not what the rules would match.

    Asking the rules directly is cheaper and wrong: a rule on a device class is
    matched for entities the naming then refuses it, so the count stood above a
    list of entities the rule does not touch. Resolving each entity is the only
    answer that cannot drift from what the user sees.
    """
    restructurer = web_ui.renamer_state["restructurer"]
    for index in range(20):
        entity_id = f"number.copy{index}_effect_speed"
        restructurer.entities[entity_id] = {
            "id": f"reg-copy{index}",
            "entity_id": entity_id,
            "device_id": "d",
            "platform": "mqtt",
            "original_name": "Effect speed",
            "has_entity_name": True,
        }
    rules = web_ui.renamer_state["naming_rules"]
    calls = []
    original_find = rules.find

    def counting_find(*args, **kwargs):
        calls.append(args)
        return original_find(*args, **kwargs)

    rules.find = counting_find
    try:
        rule = client.post(
            "/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Effektgeschwindigkeit"}
        ).get_json()["rule"]
    finally:
        rules.find = original_find

    assert rule["affected"] == 22  # the 20 copies plus both spellings in the fixture
    assert calls  # every entity is asked about, which is what makes the count true


def test_template_sample_comes_from_a_real_entity(client):
    """An example from the user's own home beats "Living room / Thermostat"."""
    data = client.get("/api/naming_templates/sample").get_json()

    assert data["entity_id"] == "number.a_effect_speed"
    assert data["context"]["area"] == "Küche"
    assert data["context"]["device"] == "Deckenleuchte"
    assert data["context"]["entity"] == "Effect speed"
    assert data["context"]["domain"] == "number"
    assert data["context"]["integration"] == "mqtt"


def test_cleanup_also_takes_a_rule_that_repeats_the_standard(client):
    """A rule naming "Effect speed" what is already called that changes nothing."""
    rules = web_ui.renamer_state["naming_rules"]
    same = rules.upsert("name", "effect_speed", None, rules.language, "Effect speed")

    listed = client.get("/api/naming/rules/unused").get_json()["rules"]
    ids = [rule["id"] for rule in listed]

    assert same["id"] in ids
    assert client.delete("/api/naming/rules/unused").get_json()["removed"] == len(ids)
    assert rules.get(same["id"]) is None


def test_unused_rules_can_be_listed_and_removed(client):
    """A rule no entity matches is offered for removal, never removed by itself."""
    rules = web_ui.renamer_state["naming_rules"]
    orphan = rules.upsert("name", "gone_with_the_device", None, rules.language, "Weg")

    listed = client.get("/api/naming/rules/unused").get_json()["rules"]
    assert orphan["id"] in [rule["id"] for rule in listed]
    assert rules.get(orphan["id"]) is not None

    removed = client.delete("/api/naming/rules/unused").get_json()["removed"]

    assert removed == len(listed)
    assert rules.get(orphan["id"]) is None


def test_template_sample_takes_the_entity_it_is_asked_for(client):
    """The user picks the entity the preview runs on."""
    entity_id = next(eid for eid in web_ui.renamer_state["restructurer"].entities if eid != "number.a_effect_speed")
    data = client.get(f"/api/naming_templates/sample?entity_id={entity_id}").get_json()

    assert data["entity_id"] == entity_id


def test_template_sample_ignores_an_entity_it_does_not_know(client):
    data = client.get("/api/naming_templates/sample?entity_id=sensor.nowhere").get_json()

    assert data["entity_id"] == "number.a_effect_speed"


def test_template_sample_entities_carry_a_name_and_an_area(client):
    rows = client.get("/api/naming_templates/sample/entities").get_json()["entities"]

    assert rows
    first = next(row for row in rows if row["entity_id"] == "number.a_effect_speed")
    assert first["area"] == "Küche"
    assert first["name"]


def test_template_sample_falls_back_without_entities(client, monkeypatch):
    web_ui.renamer_state["restructurer"].entities = {}

    async def no_registry():
        return None

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", no_registry)
    data = client.get("/api/naming_templates/sample").get_json()

    assert data["entity_id"] is None
    assert data["context"]["area"] == "Living room"


def test_a_name_for_one_entity_is_saved_before_the_registry_is_loaded(client, monkeypatch):
    """The route asks for the registry itself instead of reaching into an empty state."""
    loaded = web_ui.renamer_state["restructurer"]
    monkeypatch.setitem(web_ui.renamer_state, "restructurer", None)

    async def load():
        web_ui.renamer_state["restructurer"] = loaded

    monkeypatch.setattr(routes_entities, "ensure_registry_loaded", load)

    response = client.post("/api/set_entity_override", json={"registry_id": "reg-unknown", "override_name": "Taste 1"})

    assert response.status_code == 200
    assert "error" not in response.get_json()
    rule = web_ui.renamer_state["naming_rules"].for_entity("reg-unknown", "de")
    assert rule["targets"]["de"] == "Taste 1"
    assert rule["filters"] == [{"registry_id": "reg-unknown"}]


def test_naming_one_entity_lands_on_the_rule_that_already_says_it(client):
    """Two entities wanting one wording are two filters, not two rules."""
    client.post("/api/set_entity_override", json={"registry_id": "reg-a", "override_name": "Tempo"})
    client.post("/api/set_entity_override", json={"registry_id": "reg-b", "override_name": "Tempo"})

    rules = web_ui.renamer_state["naming_rules"]
    mine = [rule for rule in rules.rules if rule["targets"].get("de") == "Tempo"]

    assert len(mine) == 1
    assert mine[0]["filters"] == [{"registry_id": "reg-a"}, {"registry_id": "reg-b"}]


def test_clearing_the_name_takes_that_entity_off_the_rule(client):
    client.post("/api/set_entity_override", json={"registry_id": "reg-a", "override_name": "Tempo"})
    client.post("/api/set_entity_override", json={"registry_id": "reg-b", "override_name": "Tempo"})

    client.post("/api/set_entity_override", json={"registry_id": "reg-a", "override_name": ""})

    rules = web_ui.renamer_state["naming_rules"]
    mine = [rule for rule in rules.rules if rule["targets"].get("de") == "Tempo"]
    assert len(mine) == 1
    assert mine[0]["filters"] == [{"registry_id": "reg-b"}]

    client.post("/api/set_entity_override", json={"registry_id": "reg-b", "override_name": ""})
    assert not [rule for rule in rules.rules if rule["targets"].get("de") == "Tempo"]


def test_a_rule_for_one_entity_counts_as_reaching_it(client):
    """Otherwise it looks like a rule that changes nothing and gets swept away.

    It is found by its entity rather than by what the integration supplies, so
    the grouping that counts every other rule never reaches it.
    """
    rules = web_ui.renamer_state["naming_rules"]
    mine = rules.add_filter("name", "effect_speed", "de", "Nur hier", {"registry_id": "reg-a"})

    listed = client.get("/api/naming/rules").get_json()["rules"]
    found = next(rule for rule in listed if rule["id"] == mine["id"])
    unused = client.get("/api/naming/rules/unused").get_json()["rules"]

    assert found["affected"] == 1
    assert found["entities"] == [{"registry_id": "reg-a", "entity_id": "number.a_effect_speed"}]
    assert not [rule for rule in unused if rule["id"] == mine["id"]]


def test_a_filter_can_be_added_to_a_rule(client):
    rules = web_ui.renamer_state["naming_rules"]
    rule = rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-a"})

    response = client.post(f"/api/naming/rules/{rule['id']}/filters", json={"integration": "matter"})

    assert response.status_code == 200
    assert response.get_json()["rule"]["filters"] == [{"registry_id": "reg-a"}, {"integration": "matter"}]


def test_a_filter_can_be_removed_from_a_rule(client):
    rules = web_ui.renamer_state["naming_rules"]
    rule = rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-a"})
    rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-b"})

    response = client.delete(f"/api/naming/rules/{rule['id']}/filters", json={"registry_id": "reg-a"})

    assert response.status_code == 200
    assert response.get_json()["rule"]["filters"] == [{"registry_id": "reg-b"}]


def test_removing_the_last_filter_removes_the_rule(client):
    """A rule left without one would apply to every entity of its type."""
    rules = web_ui.renamer_state["naming_rules"]
    rule = rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-a"})

    response = client.delete(f"/api/naming/rules/{rule['id']}/filters", json={"registry_id": "reg-a"})

    assert response.status_code == 200
    assert response.get_json() == {"deleted": True, "rule_id": rule["id"]}
    assert rules.get(rule["id"]) is None


def test_a_filter_the_rule_does_not_have_is_refused(client):
    rules = web_ui.renamer_state["naming_rules"]
    rule = rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-a"})

    response = client.delete(f"/api/naming/rules/{rule['id']}/filters", json={"registry_id": "reg-b"})

    assert response.status_code == 400
    assert rules.get(rule["id"])["filters"] == [{"registry_id": "reg-a"}]


def test_a_request_without_a_filter_is_refused(client):
    rules = web_ui.renamer_state["naming_rules"]
    rule = rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-a"})

    assert client.post(f"/api/naming/rules/{rule['id']}/filters", json={}).status_code == 400


def test_the_filters_on_offer_are_the_ones_this_home_has(client):
    response = client.get("/api/naming/filters")

    assert response.status_code == 200
    assert response.get_json()["integrations"] == [{"integration": "mqtt", "models": []}]


def test_a_model_is_offered_with_its_maker(client):
    """ "Zigbee smart water valve" is not what anyone looks for - "SONOFF" is."""
    restructurer = web_ui.renamer_state["restructurer"]
    restructurer.devices["d"]["model"] = "Zigbee smart water valve"
    restructurer.devices["d"]["manufacturer"] = "SONOFF"

    response = client.get("/api/naming/filters")

    models = response.get_json()["integrations"][0]["models"]
    assert models == [{"model": "Zigbee smart water valve", "manufacturer": "SONOFF", "count": 2}]


def test_a_rules_wording_can_be_changed_without_touching_where_it_applies(client):
    rules = web_ui.renamer_state["naming_rules"]
    rule = rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-a"})
    rules.add_filter("name", "effect_speed", "de", "Tempo", {"registry_id": "reg-b"})

    response = client.put(f"/api/naming/rules/{rule['id']}", json={"targets": {"de": "Geschwindigkeit"}})

    assert response.status_code == 200
    changed = response.get_json()["rule"]
    assert changed["targets"]["de"] == "Geschwindigkeit"
    assert changed["filters"] == [{"registry_id": "reg-a"}, {"registry_id": "reg-b"}]


@pytest.fixture
def unread_registry(client, monkeypatch):
    """Right after a restart: nothing read yet, and reading brings the entities."""
    restructurer = web_ui.renamer_state["restructurer"]
    loaded = restructurer.entities
    monkeypatch.setattr(restructurer, "entities", {})

    async def load():
        restructurer.entities = loaded

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", load)
    return client


def test_a_preview_right_after_a_restart_reads_the_registry_first(unread_registry):
    """Nothing has read the registry yet; the preview must not call every entity unknown."""
    response = unread_registry.post("/api/naming/preview", json={"entity_id": "number.a_effect_speed"})

    assert response.status_code == 200
    assert response.get_json()["rendered"]["entity_id"] == "number.kuche_deckenleuchte_effect_speed"


def test_the_supplied_names_read_the_registry_first(unread_registry):
    """Not only the preview: the supplied names were an empty list after a restart."""
    originals = unread_registry.get("/api/naming/originals").get_json()["originals"]

    assert {item["key"] for item in originals} == {"effect_speed"}


def test_a_route_that_needs_no_registry_does_not_wait_for_it(client, monkeypatch):
    """The settings answer from their own store, also while Home Assistant is away."""
    asked = []

    async def load():
        asked.append(True)

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", load)

    assert client.get("/api/naming/settings").status_code == 200
    assert asked == []


def test_cleaning_up_against_an_unread_registry_removes_nothing(client, monkeypatch):
    """Every exception looked orphaned when Home Assistant could not be read, and all were deleted."""
    overrides = web_ui.renamer_state["naming_overrides"]
    overrides.set_entity_override("reg-a", "Tempo")
    monkeypatch.setattr(web_ui.renamer_state["restructurer"], "entities", {})

    async def unreachable():
        return None

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", unreachable)

    response = client.post("/api/naming/exceptions/cleanup")

    assert response.status_code == 503
    assert overrides.get_entity_override("reg-a") is not None


def test_deleting_a_rule_does_not_wait_for_the_registry(client, monkeypatch):
    """Deleting reads only the rules; Home Assistant may be away."""
    rule = client.post("/api/naming/learn", json={"entity_id": "number.a_effect_speed", "value": "Tempo"}).get_json()
    asked = []

    async def load():
        asked.append(True)

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", load)

    rule_id = rule["rule"]["id"]
    assert client.delete(f"/api/naming/rules/{rule_id}").status_code == 200
    assert asked == []


def test_an_unread_registry_calls_no_exception_orphaned(client, monkeypatch):
    """Listed against nothing, every exception looked like it had lost its entity."""
    web_ui.renamer_state["naming_overrides"].set_entity_override("reg-a", "Tempo")
    monkeypatch.setattr(web_ui.renamer_state["restructurer"], "entities", {})

    async def unreachable():
        return None

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", unreachable)

    rows = client.get("/api/naming/exceptions").get_json()["exceptions"]
    assert rows and not any(row["orphan"] for row in rows)


def test_a_registry_that_cannot_be_reached_does_not_fail_the_route(client, monkeypatch):
    async def broken():
        raise RuntimeError("Home Assistant is not configured yet")

    monkeypatch.setattr(routes_naming, "ensure_registry_loaded", broken)

    assert client.get("/api/naming/originals").status_code == 200
