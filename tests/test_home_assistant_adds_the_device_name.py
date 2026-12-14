"""Home Assistant 2026.12 puts the device name in front of every entity name.

Its registry migration took the device name out of the stored names, and from
then on it adds it itself, a name set by hand included. The add-on went on
writing whole names and comparing them with the stored part: the list showed
"Effekt" where Home Assistant showed "Wohnzimmer Durchgang Spot 1 Effekt", and
every apply wrote "Kammer IT Steckdose Identifizieren" onto an entity Home
Assistant then called "Kammer IT Steckdose Kammer IT Steckdose Identifizieren".
"""

import pytest

from entity_registry import EntityRegistry
from ha_names import NameNotStorable, name_to_store, shown_name

SPOT = {"id": "dev-spot", "name": "Wohnzimmer Durchgang Spot 1", "name_by_user": None}


def entry(**fields):
    """A registry entry as Home Assistant 2026.12 sends it."""
    return {"entity_id": "select.spot_effekt", "device_id": "dev-spot", "next_name_part": None, **fields}


def test_the_list_shows_the_device_name_home_assistant_puts_in_front():
    assert shown_name(entry(name="Effekt", original_name="Effect"), SPOT) == "Wohnzimmer Durchgang Spot 1 Effekt"


def test_without_a_name_of_its_own_the_supplied_one_follows_the_device_name():
    assert shown_name(entry(name=None, original_name="Effect"), SPOT) == "Wohnzimmer Durchgang Spot 1 Effect"


def test_a_supplied_name_that_carries_the_device_name_does_not_carry_it_twice():
    shown = shown_name(entry(name=None, original_name="Wohnzimmer Durchgang Spot 1 Effect"), SPOT)

    assert shown == "Wohnzimmer Durchgang Spot 1 Effect"


def test_an_older_home_assistant_shows_the_stored_name_as_it_is():
    old = {"entity_id": "select.spot_effekt", "device_id": "dev-spot", "name": "Spot Effekt"}

    assert shown_name(old, SPOT) == "Spot Effekt"


def test_an_older_home_assistant_adds_the_device_only_to_a_name_it_supplied():
    old = {"device_id": "dev-spot", "name": None, "original_name": "Effect", "has_entity_name": True}

    assert shown_name(old, SPOT) == "Wohnzimmer Durchgang Spot 1 Effect"


def test_only_what_follows_the_device_name_is_stored():
    assert name_to_store("Wohnzimmer Durchgang Spot 1 Effekt", entry(), SPOT) == "Effekt"


def test_an_older_home_assistant_stores_the_whole_name():
    old = {"device_id": "dev-spot", "name": None}

    assert name_to_store("Wohnzimmer Durchgang Spot 1 Effekt", old, SPOT) == "Wohnzimmer Durchgang Spot 1 Effekt"


def test_a_name_that_does_not_begin_with_the_device_name_is_refused_with_the_reason():
    with pytest.raises(NameNotStorable, match="Wohnzimmer Durchgang Spot 1"):
        name_to_store("Flur Effekt", entry(), SPOT)


def test_the_device_name_alone_clears_the_name_when_nothing_is_supplied():
    assert name_to_store("Wohnzimmer Durchgang Spot 1", entry(original_name=None), SPOT) == ""


class FakeSocket:
    """A registry of one entity on one device; remembers what was written."""

    def __init__(self, stored_entry, device):
        self.entry = stored_entry
        self.device = device
        self.sent = []
        self._pending = None

    async def _send_message(self, message):
        self.sent.append(message)
        self._pending = message
        return len(self.sent)

    async def _receive_message(self):
        message, answer_id = self._pending, len(self.sent)
        if message["type"] == "config/entity_registry/update":
            self.entry = {**self.entry, "name": message.get("name")}
            return {"id": answer_id, "success": True, "result": {"entity_entry": self.entry}}
        if message["type"] == "config/device_registry/list":
            return {"id": answer_id, "success": True, "result": [self.device]}
        return {"id": answer_id, "success": True, "result": self.entry}


@pytest.fixture(autouse=True)
def without_side_records(monkeypatch):
    """Only the write itself is under test here."""
    monkeypatch.setattr(EntityRegistry, "supplied_names", None)
    monkeypatch.setattr(EntityRegistry, "naming_state", None)


@pytest.mark.asyncio
async def test_a_rename_stores_the_part_after_the_device_name():
    socket = FakeSocket(entry(name="Kammer IT Steckdose Identifizieren"), SPOT)

    await EntityRegistry(socket).update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Effekt")

    update = next(m for m in socket.sent if m["type"] == "config/entity_registry/update")
    assert update["name"] == "Effekt"


@pytest.mark.asyncio
async def test_the_device_name_is_read_when_writing_not_from_a_copy():
    """A device renamed earlier in the same run is the one Home Assistant puts in front."""
    socket = FakeSocket(entry(), {**SPOT, "name_by_user": "Flur Spot"})

    await EntityRegistry(socket).update_entity("select.spot_effekt", name="Flur Spot Effekt")

    update = next(m for m in socket.sent if m["type"] == "config/entity_registry/update")
    assert update["name"] == "Effekt"


@pytest.mark.asyncio
async def test_a_name_home_assistant_cannot_show_is_not_written():
    socket = FakeSocket(entry(name="Effekt"), SPOT)

    with pytest.raises(NameNotStorable):
        await EntityRegistry(socket).update_entity("select.spot_effekt", name="Flur Effekt")

    assert not any(m["type"] == "config/entity_registry/update" for m in socket.sent)


@pytest.mark.asyncio
async def test_the_rename_reports_the_name_home_assistant_shows_not_the_stored_part():
    socket = FakeSocket(entry(), SPOT)

    result = await EntityRegistry(socket).update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Effekt")

    assert result["entity_entry"]["name"] == "Effekt"
    assert result["shown_name"] == "Wohnzimmer Durchgang Spot 1 Effekt"


@pytest.mark.asyncio
async def test_without_the_device_nothing_is_written():
    """Its name unknown, the whole name would show it twice."""
    socket = FakeSocket(entry(), {"id": "another-device", "name": "Flur"})

    with pytest.raises(Exception, match="device"):
        await EntityRegistry(socket).update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Effekt")

    assert not any(m["type"] == "config/entity_registry/update" for m in socket.sent)


def test_a_name_cleared_since_is_not_ours_even_where_the_words_match():
    """Device name plus supplied name can spell the noted name by coincidence."""
    from naming_state import NamingState

    cleared = entry(name=None, original_name="Effekt")

    assert not NamingState.still_holds("Wohnzimmer Durchgang Spot 1 Effekt", cleared, shown_name(cleared, SPOT))


@pytest.mark.asyncio
async def test_a_run_of_renames_reads_the_devices_once(monkeypatch):
    """A hundred entities are not a hundred device lists."""
    socket = FakeSocket(entry(), SPOT)
    registry = EntityRegistry(socket)

    await registry.update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Effekt")
    await registry.update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Modus")

    assert [m["type"] for m in socket.sent].count("config/device_registry/list") == 1


@pytest.mark.asyncio
async def test_a_device_renamed_in_the_run_is_read_again(monkeypatch):
    """The entities after a device rename must lose the new device name, not the old one."""
    import device_registry

    socket = FakeSocket(entry(), SPOT)
    registry = EntityRegistry(socket)
    await registry.update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Effekt")

    socket.device = {**SPOT, "name_by_user": "Flur Spot"}
    monkeypatch.setattr(device_registry, "_renames", device_registry.renames() + 1)
    await registry.update_entity("select.spot_effekt", name="Flur Spot Effekt")

    updates = [m for m in socket.sent if m["type"] == "config/entity_registry/update"]
    assert updates[-1]["name"] == "Effekt"


def test_the_device_name_alone_is_stored_as_nothing_where_the_supplied_name_is_the_device_name():
    """A main entity whose integration supplies the device name itself."""
    assert name_to_store("Wohnzimmer Durchgang Spot 1", entry(original_name="Wohnzimmer Durchgang Spot 1"), SPOT) == ""


def test_the_device_name_alone_is_refused_where_something_supplied_would_follow_it():
    with pytest.raises(NameNotStorable):
        name_to_store("Wohnzimmer Durchgang Spot 1", entry(original_name="Effect"), SPOT)


@pytest.mark.asyncio
async def test_a_name_stored_as_nothing_is_noted_as_the_supplied_one(monkeypatch):
    """Noted as a whole name, it read as changed elsewhere on every pass."""
    from naming_state import NamingState

    noted = []
    monkeypatch.setattr(EntityRegistry, "naming_state", NamingState.__new__(NamingState))
    monkeypatch.setattr(
        EntityRegistry, "_note_applied_name", lambda self, result, eid, new, name, prov: noted.append(name)
    )
    socket = FakeSocket(entry(id="reg-spot", original_name="Wohnzimmer Durchgang Spot 1"), SPOT)

    await EntityRegistry(socket).update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1")

    assert noted == [""]


@pytest.mark.asyncio
async def test_clearing_a_name_reports_what_home_assistant_shows_then():
    socket = FakeSocket(entry(name="Effekt", original_name="Effect"), SPOT)

    result = await EntityRegistry(socket).update_entity("select.spot_effekt", name="")

    assert result["shown_name"] == "Wohnzimmer Durchgang Spot 1 Effect"


def test_a_device_name_with_a_letter_that_folds_to_two_is_taken_off_whole():
    """Home Assistant matches "STRASSE" against "Straße" and leaves "Lampe"."""
    street = {"id": "dev-spot", "name": "Straße"}

    assert shown_name(entry(name=None, original_name="STRASSE Lampe"), street) == "Straße Lampe"


@pytest.mark.asyncio
async def test_without_the_entry_nothing_is_written():
    """Whether Home Assistant adds the device name is unknown, and guessing wrong writes it twice."""

    class Unreadable(FakeSocket):
        async def _receive_message(self):
            if self._pending["type"] == "config/entity_registry/get":
                return {"id": len(self.sent), "success": False, "error": {"message": "timeout"}}
            return await super()._receive_message()

    socket = Unreadable(entry(), SPOT)

    with pytest.raises(Exception, match="before naming it"):
        await EntityRegistry(socket).update_entity("select.spot_effekt", name="Wohnzimmer Durchgang Spot 1 Effekt")

    assert not any(m["type"] == "config/entity_registry/update" for m in socket.sent)
