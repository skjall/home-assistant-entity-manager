"""The work behind naming, without an HTTP request around it.

A route and an MCP tool want the same thing to happen when an entity is
renamed: write the registry, carry the change into automations, scripts and
scenes that named the old id, and drop the cached reference scan. That work
lives here so both callers do it the same way, and so it can be tested without
a web server.
"""

import logging
import os
from typing import Any, Dict, Mapping, Optional

from app_state import renamer_state, ws_url
from config_files import out_of_reach
from dependency_updater import DependencyUpdater
from entity_registry import EntityRegistry
from ha_names import shown_name
from ha_websocket import HomeAssistantWebSocket
from reference_cache import invalidate_reference_checker_cache
from registry import ensure_registry_loaded

logger = logging.getLogger(__name__)


def note_for(entity_id: str, state: Optional[Dict[str, Any]], written_name: str) -> Optional[Dict[str, Any]]:
    """What went into the name being written, for the note kept with it.

    The supplied type has to be worked out before the rename: afterwards the
    registry answers with the new name and the type that went into it is gone.
    Without this note a later rule cannot find the entity again, and the next
    proposal starts from nothing - which is how one switch came out "Steckdose"
    once and "Schalter" the next time.

    A name the user typed themselves is still noted, because the supplied type
    is a fact about the entity either way; only the claim that a rule decided
    it is dropped, since none did.
    """
    if state is None:
        return None
    restructurer = renamer_state.get("restructurer")
    if restructurer is None:
        return None
    try:
        _, proposed_name = restructurer.generate_new_entity_id(entity_id, state)
        note = provenance_for(entity_id)
    except Exception as error:  # noqa: BLE001 - a note must never fail a rename
        logger.warning("Could not work out what named %s: %s", entity_id, error)
        return None
    if note and written_name and proposed_name != written_name:
        return {**note, "won_by": "user", "rule_id": None}
    return note


async def state_of(entity_id: str) -> Optional[Dict[str, Any]]:
    """The one state a single rename needs, without fetching all of them."""
    client = renamer_state.get("client")
    if client is None:
        return None
    try:
        return await client.get_entity(entity_id)
    except Exception as error:  # noqa: BLE001 - a note must never fail a rename
        logger.warning("Could not read the state of %s: %s", entity_id, error)
        return None


async def rename_entity(
    old_entity_id: str,
    new_entity_id: Optional[str] = None,
    friendly_name: Optional[str] = None,
    provenance: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Rename one entity and carry the change through what refers to it.

    Returns what happened, including which dependencies were rewritten. A
    rename that changes nothing is reported as skipped rather than done.

    ``provenance`` says where the name came from - which type name, which rule,
    which templates - and is kept with it so a later read can tell our own name
    from one somebody typed afterwards.
    """
    id_changed = bool(new_entity_id) and old_entity_id != new_entity_id
    if not id_changed and friendly_name is None:
        return {"success": True, "skipped": True, "message": "No changes needed"}

    token = os.getenv("HA_TOKEN")
    ws = HomeAssistantWebSocket(ws_url(), token)
    await ws.connect()
    try:
        registry = EntityRegistry(ws)
        renamed = await registry.rename_entity(
            old_entity_id=old_entity_id,
            new_entity_id=new_entity_id if id_changed else None,
            friendly_name=friendly_name,
            provenance=provenance,
        )
    finally:
        await ws.disconnect()

    if not renamed:
        raise RuntimeError(f"Home Assistant refused to rename {old_entity_id}")

    # What the registry holds now, read back after the write - not what was
    # asked for. Home Assistant numbers a colliding id and cuts a long name,
    # and the caller has to show what is true, not what it wanted.
    stored = renamed.get("entity_entry") if isinstance(renamed, dict) else None
    stored = stored if isinstance(stored, dict) else {}
    written_id = stored.get("entity_id") or new_entity_id or old_entity_id
    # The name Home Assistant shows now, which is more than the part it stores
    # where it puts the device name in front itself.
    written_name = renamed.get("shown_name", friendly_name) if stored else friendly_name

    logger.info("Renamed entity: %s -> %s (%s)", old_entity_id, written_id, written_name)
    result: Dict[str, Any] = {
        "success": True,
        "old_entity_id": old_entity_id,
        "new_entity_id": written_id,
        "new_friendly_name": written_name,
        # The rename was read back out of the registry, not just acknowledged.
        "verified": bool(stored),
    }

    # What follows depends on the id that is really there, not the one asked for.
    id_changed = written_id != old_entity_id

    if not id_changed:
        result["dependencies_checked"] = False
        result["dependencies_reason"] = "entity_id_unchanged"
        invalidate_reference_checker_cache()
        return result

    # An id that changed leaves every automation, script and scene that named
    # the old one pointing at nothing.
    try:
        updater = DependencyUpdater(os.getenv("HA_URL"), token)
        updated = await updater.update_all_dependencies(old_entity_id, written_id)
        result["dependencies_checked"] = True
        result["dependencies_updated"] = {
            "total": updated["total_success"],
            "scenes": updated["scenes"]["success"],
            "scripts": updated["scripts"]["success"],
            "automations": updated["automations"]["success"],
        }
        if updated["total_success"]:
            logger.info("Updated %d dependencies for %s", updated["total_success"], old_entity_id)
        if updated["total_failed"]:
            result["dependencies_failed"] = {
                "total": updated["total_failed"],
                "scenes": updated["scenes"]["failed"],
                "scripts": updated["scripts"]["failed"],
                "automations": updated["automations"]["failed"],
            }
            logger.warning("Failed to update %d dependencies for %s", updated["total_failed"], old_entity_id)
    except Exception as error:
        logger.error("Error updating dependencies for %s: %s", old_entity_id, error)
        result["dependencies_checked"] = False
        result["dependencies_error"] = str(error)

    # Packages, includes and YAML-mode dashboards are not written by the
    # configuration API, so the old id is still sitting in them.
    by_hand = out_of_reach(old_entity_id, written_id)
    if by_hand:
        result["references_by_hand"] = by_hand
        logger.warning("%d reference(s) to %s are only in YAML", len(by_hand), old_entity_id)

    invalidate_reference_checker_cache()
    return result


async def proposed_naming(entity_id: str, entity_name: Optional[str] = None) -> Dict[str, Any]:
    """What the entity would be called under the current rules and templates.

    ``entity_name`` tries out a different type name without saving anything.
    """
    await ensure_registry_loaded()
    restructurer = renamer_state["restructurer"]
    entry = restructurer.entities.get(entity_id)
    if not entry:
        raise LookupError(f"unknown entity: {entity_id}")

    new_entity_id, new_name = restructurer.generate_new_entity_id(entity_id, entry, entity_name)
    # Number away from ids other entities hold, as a batched rename would.
    domain, _, object_id = new_entity_id.partition(".")
    taken = set(restructurer.entities) - {entity_id}
    suffix = 1
    while new_entity_id in taken and object_id:
        suffix += 1
        new_entity_id = f"{domain}.{object_id}_{suffix}"
    if suffix > 1 and new_name:
        new_name = f"{new_name} {suffix}"

    resolution = restructurer.last_resolutions.get(entity_id) or {}
    noted = _noted_type_part(resolution)
    return {
        "entity_id": entity_id,
        "current_name": shown_name(entry, restructurer.devices.get(entry.get("device_id") or "")),
        "proposed_entity_id": new_entity_id,
        "proposed_name": new_name,
        "name_comes_from": resolution.get("won_by"),
        "rule_id": resolution.get("rule_id"),
        # Both out of one reading: they are the same fact - what went into the
        # name - and asking twice let them answer differently, which a reader
        # comparing the two to decide whether to rename would read as the entity
        # supplying a word that nothing supplied.
        "supplied_name": noted,
        # The type part as it went in, kept with the name once it is written so
        # a later read gets it back without taking the rendered name apart.
        # What went in, not what came out: a rule the user edits afterwards has
        # to reach this entity again, and it only does if the note hands it the
        # word the rule matches on.
        #
        # None where the resolution says neither: "" is the note for a name that
        # has no type part at all, and writing it for "nothing to say about the
        # type part" had the next run strip the type part off a name that has
        # one. provenance_for below says the same thing.
        #
        # Asked for as "is there a string", not "is there something truthy": a
        # resolution that says the type part is empty says "" , and reading that
        # as nothing put the question back that it had just answered.
        "base_entity": noted,
    }


def _as_type_part(value: Any) -> Optional[str]:
    """``value`` where it is a type part at all, None where it is not.

    A string is one, "" included - that is the statement that the name is area
    and device and ends there. Anything else says nothing about the type part,
    and saying nothing is what None is for. Both readings of a type part go
    through here so they cannot come to differ.
    """
    return value if isinstance(value, str) else None


def _noted_type_part(resolution: Mapping[str, Any]) -> Optional[str]:
    """What the resolution says the type part was, or None where it says nothing.

    What went into the name, not what came out of it: a rule the user edits
    afterwards only reaches this entity again if the note hands it back the word
    the rule matches on.

    "" is an answer - a name built out of area and device with no type part - and
    it is kept as one. Asked for with ``or``, it read as no answer at all, and
    the note then said "nothing recorded" about a name whose type part is
    genuinely empty, which put the question back that it had just answered.

    Only the input, never the value: the value is what the rules made of it, and
    a note holding "Bewegung" where "Motion" went in is a note no rule the user
    writes about "Motion" can be found by. Nothing recorded is the honest answer
    for a resolution that does not say what went in - the next read works it out
    from the name and records it (NamingState.resupply).
    """
    return _as_type_part(resolution.get("input"))


def provenance_for(entity_id: str) -> Optional[Dict[str, Any]]:
    """The note for a name the restructurer has just worked out.

    It reads the resolution left behind by the last naming of this entity, so
    the caller has to have named it just now; one working from a proposal made
    earlier gets None rather than a claim that may since have gone stale.
    """
    restructurer = renamer_state.get("restructurer")
    resolution = (getattr(restructurer, "last_resolutions", None) or {}).get(entity_id)
    # An empty one says as little as none at all: every field of the note is read
    # out of it, so what it would hold is "nothing" in each of them - which is
    # what no note says too, and without claiming a naming that nothing recorded.
    if not resolution:
        return None
    return {
        # What went into the name, not what came out of it: a rule the user
        # edits afterwards only reaches this entity again if the note hands it
        # back the word the rule matches on.
        #
        # And None where it says neither, as the proposal above does: "" is the
        # note for a name that has no type part at all, so the entity renamed
        # one at a time was noted as having none and the next run proposed
        # stripping the type part off a name that has one.
        "base_entity": _noted_type_part(resolution),
        "won_by": resolution.get("won_by") or "",
        "rule_id": resolution.get("rule_id"),
        "template_hash": renamer_state["naming_templates"].fingerprint(),
    }


def provenance_of(proposed: Dict[str, Any]) -> Dict[str, Any]:
    """Turn a proposal into the note that is kept with the written name.

    A proposal that says nothing about the type part leaves the note saying
    nothing about it. "" is a statement - the name is area and device and ends
    there - and writing it where nothing was worked out had the next run
    propose stripping the type part off a name that has one.

    Which is why None here takes nothing away from an entity that genuinely has
    no type part: that entity says so with "", a string, and a string is kept as
    it is. None is only for a proposal whose type part is not a string at all -
    absent, or null - and there is nothing to keep in that.
    """
    return {
        "base_entity": _as_type_part(proposed.get("base_entity")),
        "won_by": proposed.get("name_comes_from") or "",
        "rule_id": proposed.get("rule_id"),
        "template_hash": renamer_state["naming_templates"].fingerprint(),
    }


# One call applies this many names. A whole home in one request would run for
# minutes with nobody able to see how far it got, and a mistaken one would be
# that much harder to undo.
APPLY_LIMIT = 100


async def apply_naming(entity_ids: list) -> Dict[str, Any]:
    """Write the proposed name and id of each entity into Home Assistant.

    Each entity is reported on its own and one that fails does not stop the
    rest, so a single wrong id costs one rename instead of the whole batch. The
    proposal is worked out per entity as its turn comes, so a name that only
    collides because of an earlier rename in the same call is numbered against
    what is by then already there.
    """
    if not entity_ids:
        raise ValueError("name at least one entity")
    if len(entity_ids) > APPLY_LIMIT:
        raise ValueError(f"at most {APPLY_LIMIT} entities per call, got {len(entity_ids)}")

    results = []
    for entity_id in entity_ids:
        try:
            proposed = await proposed_naming(entity_id)
            if proposed["proposed_entity_id"] == entity_id and proposed["proposed_name"] == proposed["current_name"]:
                # Applying the same names again would rewrite the registry for
                # nothing and cost every dependent automation a reload.
                results.append({"entity_id": entity_id, "success": True, "skipped": True, "message": "Already named"})
                continue
            outcome = await rename_entity(
                entity_id,
                proposed["proposed_entity_id"],
                proposed["proposed_name"],
                provenance=provenance_of(proposed),
            )
        except Exception as error:  # noqa: BLE001 - one bad id must not stop the rest
            logger.warning("apply_naming failed for %s: %s", entity_id, error)
            results.append({"entity_id": entity_id, "success": False, "error": str(error)})
            continue
        results.append({"entity_id": entity_id, **outcome})

    return {
        "renamed": sum(1 for row in results if row.get("success") and not row.get("skipped")),
        "unchanged": sum(1 for row in results if row.get("skipped")),
        "failed": sum(1 for row in results if not row.get("success")),
        "results": results,
    }
