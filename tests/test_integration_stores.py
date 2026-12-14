"""Integrations that keep entity ids in their own store.

A floor-plan integration keeps the door sensor of every room in
`.storage/thermal_zones`. Nothing carries a rename into it - the integration
holds the store in memory and would write over an edit from outside - so the
least that has to happen is that the user is told before renaming.
"""

import json

from config_files import ConfigFiles, out_of_reach

FLOOR_PLAN = {"version": 1, "key": "thermal_zones", "data": {"rooms": [{"door": "binary_sensor.door_hall"}]}}


def make(tmp_path, **stores):
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n")
    folder = tmp_path / ".storage"
    folder.mkdir()
    for name, content in stores.items():
        (folder / name.replace("__", ".")).write_text(json.dumps(content, indent=2))
    return ConfigFiles(root=str(tmp_path))


def test_a_store_that_names_the_entity_is_found_with_its_line(tmp_path):
    files = make(tmp_path, thermal_zones=FLOOR_PLAN)

    found = files.mentions("binary_sensor.door_hall")

    assert [(one.path, one.in_a_store) for one in found] == [(".storage/thermal_zones", True)]
    assert "binary_sensor.door_hall" in found[0].text


def test_a_rename_says_the_store_still_names_the_old_id(tmp_path):
    files = make(tmp_path, thermal_zones=FLOOR_PLAN)

    left = out_of_reach("binary_sensor.door_hall", "binary_sensor.door_hall_tur", files)

    assert [(one["path"], one["in_a_store"]) for one in left] == [("/config/.storage/thermal_zones", True)]


def test_what_home_assistant_keeps_current_itself_is_not_reported(tmp_path):
    named = {"data": {"entities": [{"entity_id": "binary_sensor.door_hall"}]}}
    files = make(
        tmp_path,
        core__entity_registry=named,
        core__config_entries=named,
        homeassistant__exposed_entities=named,
        lovelace__dashboard_main=named,
        trace__saved_traces=named,
        spook__entity_renames=named,
        **{"thermal_zones.bak-20260916": named},
        core__entity_registry__backup=named,
    )

    assert files.mentions("binary_sensor.door_hall") == []


def test_a_store_is_not_searched_for_dead_references(tmp_path):
    """Strings in a store that look like entity ids are not all references, and the store is not the user's to edit."""
    from reference_checker import ReferenceChecker

    checker = ReferenceChecker("http://ha", "token")
    checker.config_files = make(tmp_path, thermal_zones=FLOOR_PLAN)

    assert checker._broken_in_the_yaml(existing=set()) == []


def test_dependencies_names_the_store_even_where_home_assistant_does_not_answer(tmp_path, monkeypatch):
    import config_files
    import web_ui

    monkeypatch.setattr(config_files, "_shared", make(tmp_path, thermal_zones=FLOOR_PLAN))

    async def unreachable():
        raise RuntimeError("Home Assistant is restarting")

    monkeypatch.setattr(web_ui, "init_client", unreachable)
    web_ui.app.config["TESTING"] = True

    answer = web_ui.app.test_client().get("/api/dependencies/binary_sensor.door_hall").get_json()

    assert answer["Stores"] == ["/config/.storage/thermal_zones:7"]
