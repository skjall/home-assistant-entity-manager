"""Changing a single entity or a single device.

Renaming, deleting, enabling and assigning an area all end up writing to Home
Assistant's registries. The long ones (a device with many entities) run as
background jobs on the shared worker; the short ones answer in the request.
"""

import asyncio
import logging
import os
from typing import Any
import uuid

from flask import Blueprint, jsonify, request

from app_state import init_client, renamer_state, ws_url
from config_files import out_of_reach
from dependency_updater import DependencyUpdater
from device_registry import DeviceRegistry
from entity_registry import EntityRegistry
from entity_restructurer import EntityRestructurer
from ha_names import device_name, shown_name
from ha_websocket import HomeAssistantWebSocket
from jobs import STATE_COMPLETED, STATE_FAILED, iso_now, new_job
from naming_exception_adoption import supplied_key
from naming_rules import NamingRuleError
import naming_service
from routes_naming import ensure_registry_loaded
from sanitize import (
    sanitize_entity_id,
    sanitize_name,
    sanitize_registry_id,
    validate_json_input,
)
from z2m import sync_z2m_name

logger = logging.getLogger(__name__)

entities = Blueprint("entities", __name__)


@entities.route("/api/set_entity_override", methods=["POST"])
def set_entity_override():
    """Setze Entity Name Override"""
    # Create new event loop for this request
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_set_entity_override_async())
    finally:
        loop.close()


async def _set_entity_override_async():
    """Async implementation of set_entity_override"""
    data = request.json
    is_valid, error = validate_json_input(data, ["registry_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    registry_id = sanitize_registry_id(data.get("registry_id"))
    override_name = sanitize_name(data.get("override_name"))

    if not registry_id:
        return jsonify({"error": "Invalid registry ID"}), 400

    try:
        # The registry says which entity the registry id belongs to, so it has
        # to be there before the override can be turned into a name.
        await ensure_registry_loaded()

        # Finde die Entity ID basierend auf der Registry ID
        entity_id = None
        for eid, entity in renamer_state["restructurer"].entities.items():
            if entity.get("id") == registry_id:
                entity_id = eid
                break

        # A name for one entity is a rule that applies in one place. The rule
        # already saying that word gains this entity as another filter rather
        # than being written a second time beside itself.
        rules = renamer_state["naming_rules"]
        one = {"registry_id": registry_id}
        if override_name:
            entry = renamer_state["restructurer"].entities.get(entity_id or "", {})
            try:
                rules.add_filter(
                    "name",
                    supplied_key(entry, override_name),
                    rules.language,
                    override_name,
                    one,
                    learned_from=entity_id,
                )
            except NamingRuleError as error:
                return jsonify({"error": str(error)}), 400
        else:
            existing = rules.for_entity(registry_id, rules.language)
            if existing is not None:
                rules.remove_filter(existing["id"], one)
            renamer_state["naming_overrides"].remove_entity_override(registry_id)
        renamer_state["type_mappings"]._refresh_user_view()

        # Calculate the new entity ID and friendly name with the override
        new_id = None
        new_friendly_name = None

        if entity_id:
            # Get current entity state for proper calculation
            client = await init_client()
            states = await client.get_states()
            entity_state = next(
                (s for s in states if s["entity_id"] == entity_id), {"entity_id": entity_id, "attributes": {}}
            )

            # Calculate with current override
            new_id, new_friendly_name = renamer_state["restructurer"].generate_new_entity_id(entity_id, entity_state)

            if override_name:
                # Update the friendly name in Home Assistant
                base_url = os.getenv("HA_URL")
                token = os.getenv("HA_TOKEN")
                ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

                ws = HomeAssistantWebSocket(ws_url, token)
                await ws.connect()

                try:
                    entity_registry = EntityRegistry(ws)
                    # Update nur den Friendly Name, nicht die Entity ID
                    await entity_registry.update_entity(
                        entity_id=entity_id,
                        name=new_friendly_name,
                        provenance=naming_service.provenance_for(entity_id),
                    )
                    logger.info(f"Entity {entity_id} Friendly Name aktualisiert zu: {new_friendly_name}")
                finally:
                    await ws.disconnect()

        return jsonify(
            {
                "success": True,
                "new_id": new_id,
                "new_friendly_name": new_friendly_name,
                "has_override": bool(override_name),
            }
        )
    except Exception as e:
        logger.error(f"Fehler beim Setzen des Entity Override: {e}")
        return jsonify({"error": str(e)}), 500


@entities.route("/api/enable_entity", methods=["POST"])
def enable_entity():
    """Enable a disabled entity"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_enable_entity_async())
    finally:
        loop.close()


async def _enable_entity_async():
    """Async implementation of enable_entity"""
    data = request.json
    is_valid, error = validate_json_input(data, ["entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    entity_id = sanitize_entity_id(data.get("entity_id"))

    if not entity_id:
        return jsonify({"error": "Invalid entity ID"}), 400

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            entity_registry = EntityRegistry(ws)
            await entity_registry.update_entity(entity_id=entity_id, enable=True)
            logger.info(f"Enabled entity: {entity_id}")

            return jsonify({"success": True, "entity_id": entity_id})
        finally:
            await ws.disconnect()

    except Exception as e:
        error_msg = str(e)
        logger.error(f"Error enabling entity {entity_id}: {error_msg}")

        # Check if device is disabled
        if "Device is disabled" in error_msg:
            return (
                jsonify(
                    {
                        "error": "device_disabled",
                        "message": "Cannot enable entity because the device is disabled. Enable the device first.",
                    }
                ),
                400,
            )

        return jsonify({"error": error_msg}), 500


@entities.route("/api/enable_all", methods=["POST"])
def enable_all():
    """Enqueue enabling a batch of disabled entities as a background job.

    Enabling many entities one WS call at a time can exceed the Ingress timeout,
    so the batch runs in the worker and the frontend polls the returned job.
    """
    data = request.json or {}
    entity_ids = [eid for eid in (sanitize_entity_id(x) for x in data.get("entity_ids", [])) if eid]
    if not entity_ids:
        return jsonify({"error": "No entities selected"}), 400

    job = new_job("enable_all", {"entity_ids": entity_ids}, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


async def enable_all_handler(job, ctx):
    """Enable a batch of disabled entities, reporting progress per entity."""
    entity_ids = job["payload"]["entity_ids"]

    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    enabled = []
    failed = []
    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()
    try:
        entity_registry = EntityRegistry(ws)
        total = len(entity_ids)
        ctx.progress(0, total)
        for index, entity_id in enumerate(entity_ids):
            try:
                await entity_registry.update_entity(entity_id=entity_id, enable=True)
                enabled.append(entity_id)
                logger.info(f"Enabled entity: {entity_id}")
                ctx.log("ENABLE", entity_id)
            except Exception as e:
                logger.error(f"Error enabling entity {entity_id}: {e}")
                failed.append({"entity_id": entity_id, "error": str(e)})
                ctx.log("ERROR", f"{entity_id}: {e}")
            ctx.progress(index + 1, total, current=entity_id)
    finally:
        await ws.disconnect()

    return {"enabled": enabled, "failed": failed, "message": f"{len(enabled)} entities enabled"}


renamer_state["worker"].register("enable_all", enable_all_handler)


@entities.route("/api/enable_device", methods=["POST"])
def enable_device():
    """Enable a disabled device"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_enable_device_async())
    finally:
        loop.close()


async def _enable_device_async():
    """Async implementation of enable_device"""
    data = request.json
    is_valid, error = validate_json_input(data, ["device_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    device_id = sanitize_registry_id(data.get("device_id"))

    if not device_id:
        return jsonify({"error": "Invalid device ID"}), 400

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            device_registry = DeviceRegistry(ws)
            await device_registry.enable_device(device_id)
            logger.info(f"Enabled device: {device_id}")

            return jsonify({"success": True, "device_id": device_id})
        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error enabling device {device_id}: {e}")
        return jsonify({"error": str(e)}), 500


@entities.route("/api/assign_device_area", methods=["POST"])
def assign_device_area():
    """Assign a device to an area"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_assign_device_area_async())
    finally:
        loop.close()


async def _assign_device_area_async():
    """Async implementation of assign_device_area"""
    data = request.json
    # area_id is required even though null is a meaningful value for it. A key
    # that never arrived is a caller who meant something else -- a misspelled
    # parameter, a field lost on the way -- and clearing the device's area is
    # far too much to read into silence. Only an area_id spelled out as null
    # asks for that.
    is_valid, error = validate_json_input(data, ["device_id", "area_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    device_id = sanitize_registry_id(data.get("device_id"))

    if not device_id:
        return jsonify({"error": "Invalid device ID"}), 400

    supplied_area = data["area_id"]
    area_id = None
    if supplied_area is not None:
        area_id = sanitize_registry_id(supplied_area)
        # An area that cannot be read is not an area of none. Saying so beats
        # quietly emptying the field the caller was trying to fill.
        if not area_id:
            return jsonify({"error": "Invalid area ID"}), 400

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            device_registry = DeviceRegistry(ws)
            await device_registry.assign_area(device_id, area_id)
            logger.info(f"Assigned device {device_id} to area {area_id}")

            return jsonify({"success": True, "device_id": device_id, "area_id": area_id})
        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error assigning device {device_id} to area: {e}")
        return jsonify({"error": str(e)}), 500


@entities.route("/api/rename_entity", methods=["POST"])
def rename_entity():
    """Directly rename a single entity (entity_id and/or friendly_name)"""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_rename_entity_async())
    finally:
        loop.close()


async def _rename_entity_async():
    """Async implementation of rename_entity"""
    data = request.json
    is_valid, error = validate_json_input(data, ["old_entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    old_entity_id = sanitize_entity_id(data.get("old_entity_id"))
    new_entity_id = sanitize_entity_id(data.get("new_entity_id")) if data.get("new_entity_id") else None
    new_friendly_name = sanitize_name(data.get("new_friendly_name"))

    if not old_entity_id:
        return jsonify({"error": "Invalid old_entity_id"}), 400

    if not new_entity_id and not new_friendly_name:
        return jsonify({"error": "new_entity_id or new_friendly_name required"}), 400

    state = await naming_service.state_of(old_entity_id)
    try:
        result = await naming_service.rename_entity(
            old_entity_id,
            new_entity_id,
            new_friendly_name,
            provenance=naming_service.note_for(old_entity_id, state, new_friendly_name or ""),
        )
    except Exception as error:
        logger.error(f"Error renaming entity {old_entity_id}: {error}")
        _record_single_rename(old_entity_id, new_entity_id, new_friendly_name, error=error)
        return jsonify({"error": str(error)}), 500
    if not result.get("skipped"):
        _record_single_rename(
            old_entity_id,
            result.get("new_entity_id") or new_entity_id,
            result.get("new_friendly_name") or new_friendly_name,
            verified=result.get("verified", False),
        )
    return jsonify(result)


def _record_single_rename(old_id, new_id, name, error=None, verified=True):
    """Put a rename of one entity in the log, where every run already is.

    Renaming from the list wrote nothing down: it happened, the toast faded,
    and the log in the settings - which is where one goes to find out what
    happened - did not know about it. A failure was worse, because the message
    was gone before it could be read.
    """
    store = renamer_state.get("job_store")
    if store is None:
        return
    written = new_id or old_id
    job = new_job("rename_entity", {"entity_id": old_id}, job_id=uuid.uuid4().hex)
    job["progress"] = {"done": 1, "total": 1, "current": written}
    if error is None:
        job["state"] = STATE_COMPLETED
        job["result"] = {"success": [written]}
        job["log"] = [{"ts": iso_now(), "step": "RENAME", "message": f"{old_id} -> {written} ({name})"}]
        if not verified:
            job["log"].append(
                {"ts": iso_now(), "step": "UNVERIFIED", "message": f"{old_id} -> {written}: written, not read back"}
            )
    else:
        job["state"] = STATE_FAILED
        job["error"] = str(error)
        job["result"] = {"failed": [old_id]}
        job["log"] = [{"ts": iso_now(), "step": "ERROR", "message": f"{old_id}: {error}"}]
    job["updated"] = iso_now()
    store.save(job)


@entities.route("/api/apply_naming", methods=["POST"])
def apply_naming():
    """Write the proposed names of several entities, in one request."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_apply_naming_async())
    finally:
        loop.close()


async def _apply_naming_async():
    data = request.json or {}
    wanted = data.get("entity_ids")
    if not isinstance(wanted, list) or not all(isinstance(one, str) for one in wanted):
        return jsonify({"error": "entity_ids must be a list of entity ids"}), 400

    entity_ids = [sanitize_entity_id(one) or one for one in wanted]
    try:
        return jsonify(await naming_service.apply_naming(entity_ids))
    except ValueError as error:
        return jsonify({"error": str(error)}), 400


@entities.route("/api/delete_entity", methods=["POST"])
def delete_entity():
    """Delete an orphaned entity from the registry."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_delete_entity_async())
    finally:
        loop.close()


async def _delete_entity_async():
    """Async implementation of delete_entity."""
    data = request.json
    is_valid, error = validate_json_input(data, ["entity_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    entity_id = sanitize_entity_id(data.get("entity_id"))

    if not entity_id:
        return jsonify({"error": "Invalid entity_id"}), 400

    logger.info(f"Deleting entity: {entity_id}")

    try:
        base_url = os.getenv("HA_URL")
        token = os.getenv("HA_TOKEN")
        ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

        ws = HomeAssistantWebSocket(ws_url, token)
        await ws.connect()

        try:
            entity_registry = EntityRegistry(ws)
            result = await entity_registry.remove_entity(entity_id)

            return jsonify(
                {
                    "success": True,
                    "entity_id": entity_id,
                    "already_gone": bool(result.get("already_gone")),
                    "message": f"Entity {entity_id} deleted",
                }
            )

        finally:
            await ws.disconnect()

    except Exception as e:
        logger.error(f"Error deleting entity {entity_id}: {e}")
        return jsonify({"error": str(e)}), 500


@entities.route("/api/rename_device", methods=["POST"])
def rename_device():
    """Enqueue a device rename as a background job and return the job.

    Renaming a device cascades to all its entities, which can take long enough to
    exceed the Ingress/proxy timeout. Input is validated and sanitized here in the
    request thread (the worker thread has no request context); the work itself
    runs in the background worker and the frontend polls the returned job.
    """
    data = request.json
    is_valid, error = validate_json_input(data, ["device_id"])
    if not is_valid:
        return jsonify({"error": error}), 400

    device_id = sanitize_registry_id(data.get("device_id"))
    if not device_id:
        return jsonify({"error": "Invalid device ID"}), 400

    # Without a name until one is asked for: written as null, a job carrying
    # "new_name" that means "no rename" reads to anything that asks whether the
    # key is there as a rename with nothing to write.
    payload: dict[str, Any] = {"device_id": device_id}

    # The name is optional: a device that only moves to another area is renamed
    # by its template rather than by hand, and may come out called the same.
    supplied_name = data.get("new_name")
    if supplied_name is not None:
        new_name = sanitize_name(supplied_name)
        if not new_name:
            return jsonify({"error": "Invalid device name"}), 400
        payload["new_name"] = new_name

    # A key that never arrived is a caller who meant something else, so only an
    # area_id spelled out asks for the area to be written - null to clear it.
    if "area_id" in data:
        supplied_area = data["area_id"]
        area_id = None
        if supplied_area is not None:
            area_id = sanitize_registry_id(supplied_area)
            if not area_id:
                return jsonify({"error": "Invalid area ID"}), 400
        payload["area_id"] = area_id
        payload["set_area"] = True

    if payload.get("new_name") is None and not payload.get("set_area"):
        return jsonify({"error": "Nothing to change: neither a name nor an area"}), 400

    # Nothing here asks whether an area was named: this route writes "set_area"
    # only where it writes "area_id" beside it, so the one cannot arrive without
    # the other. A payload that carries the flag alone was written somewhere else,
    # and the worker answers for it where it reads it.

    # Do not rename the same device twice concurrently.
    for existing in renamer_state["job_store"].list_unfinished():
        if existing.get("type") == "rename_device" and existing.get("payload", {}).get("device_id") == device_id:
            return (
                jsonify({"error": "A rename for this device is already in progress", "job_id": existing["job_id"]}),
                409,
            )

    job = new_job("rename_device", payload, job_id=uuid.uuid4().hex)
    renamer_state["job_store"].save(job)
    renamer_state["worker"].enqueue(job)
    return jsonify(job), 202


def _capture_device_entity_naming(
    restructurer: EntityRestructurer,
    device_id: str,
    states: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Capture the type part of every entity name, and where it came from.

    Taken before the device is renamed, because the type part is what the
    device name is stripped off of: a helper built in the interface carries the
    device name of its creation day inside the name the integration supplies,
    and once the device is called something else, that name can no longer be
    told from the type part. This is also what the note kept with a written
    name holds, so both come from the same reading.
    """
    states_by_id = {state["entity_id"]: state for state in states}
    captured: dict[str, dict[str, Any]] = {}
    for entity_id, entity_info in restructurer.entities.items():
        if entity_info.get("device_id") != device_id:
            continue
        name = restructurer.build_naming_context(entity_id, states_by_id.get(entity_id, {}))["entity"]
        resolution = restructurer.last_resolutions.get(entity_id) or {}
        captured[entity_id] = {
            # What went into the name, not what came out of it: a rule the user
            # edits afterwards only reaches this entity again if the note hands
            # it back the word the rule matches on.
            # An entity with no name of its own supplies nothing, and what it
            # is called is then the bracket that tells it from its siblings.
            # Storing the empty word there lost that bracket, and with it the
            # only thing the entity was told apart by.
            "base_entity": resolution.get("input") or name,
            # And what came out of it, which is what the name is built from.
            # The two are the same word until a rule or a translation changes
            # it; rendering the first one wrote the name past the rule that
            # decided it - "Tür" where the user's rule says "Zustand".
            "type_part": name,
            "won_by": resolution.get("won_by") or "",
            "rule_id": resolution.get("rule_id"),
        }
    return captured


def _provenance_note(reading: dict[str, Any], template_hash: str) -> dict[str, Any]:
    """The note kept with a written name.

    Named one by one rather than by what is left out: the capture carries what
    the job needs, which is more than the note is for. The type part is for the
    name; the note keeps the word that went in, so a rule the user edits
    afterwards still finds the entity by what it matches on.
    """
    # Always the same keys: an entity that turned up only after the capture
    # left a note of nothing but the fingerprint, and a reader asking it what
    # went into the name found no key at all rather than an empty answer.
    #
    # Two of the three stay None where there is nothing. For the rule id, ""
    # would be an id, and a reader telling a name no rule decided from one
    # decided by a rule since deleted would be told the same for both. For the
    # type part, "" is a statement about the name - it is area and device and
    # ends there - and an entity that turned up only after the capture was read
    # would have had that statement made on its behalf, with the next run
    # proposing the type part away. It is None on every other way into the state
    # file (naming_service.provenance_of) too.
    noted = reading.get("base_entity")
    return {
        "base_entity": noted if isinstance(noted, str) else None,
        "won_by": reading.get("won_by") or "",
        "rule_id": reading.get("rule_id") or None,
        "template_hash": template_hash,
    }


def _plan_device_entity_changes(
    restructurer: EntityRestructurer,
    device_id: str,
    states: list[dict[str, Any]],
    captured: dict[str, dict[str, Any]],
) -> list[tuple[str, str, str]]:
    """Generate entity changes for a renamed device with the active templates."""
    states_by_id = {state["entity_id"]: state for state in states}
    # The context is built once more here, against the renamed device, because
    # the area and the device part of the name come from it. Only the type part
    # is taken from the reading before the rename, where the device name could
    # still be told from it. An entity with no reading - one the registry
    # reports only after the rename - has nothing to hand over and is named
    # from the fresh context alone.
    changes = [
        (
            entity_id,
            *restructurer.generate_new_entity_id(
                entity_id,
                states_by_id.get(entity_id, {}),
                (captured.get(entity_id) or {}).get("type_part"),
            ),
        )
        for entity_id, entity_info in restructurer.entities.items()
        if entity_info.get("device_id") == device_id
    ]
    return restructurer.deduplicate_entity_ids(changes)


async def rename_device_handler(job, ctx):
    """Move a device, rename it, and cascade both to all of its entities.

    Writes the area first, because the device name is built out of it, then the
    device name, aligns the Z2M friendly name, and for every entity of the
    device rebuilds its friendly name and entity id and rewrites references in
    automations/scenes/scripts. Area and name are each optional, so one run
    applies whichever of them the user staged. Progress is reported per entity
    so the UI can show a live bar. Runs inside the worker (serial, off the
    request path).
    """
    payload = job["payload"]
    device_id = payload["device_id"]
    new_name = payload.get("new_name")
    # Asked for and empty is not the same as not asked for: a job carrying "" -
    # a call straight to the API, or a job store somebody edited - had the rename
    # skipped and the run reported as done. A name is a string; anything else,
    # including 0 and False, is refused here rather than read as "no rename" by
    # the truth test that writes it.
    if new_name is not None and (not isinstance(new_name, str) or not new_name.strip()):
        raise RuntimeError("A rename needs a name")
    # And the key carrying null is the same kind of payload: this route omits the
    # key where no rename is asked for, so a null was written by something else -
    # read as "no rename", the job skipped it and reported success. The check above
    # steps over null, which is why this one is here rather than folded into it;
    # tests/test_one_run_for_a_device.py holds both down.
    if "new_name" in payload and payload["new_name"] is None:
        raise RuntimeError("A rename needs a name")
    # The flag where it is spelled out, and the key standing alone where it is
    # not: a caller that says "set_area": false and names an area beside it is
    # saying not to move the device, and reading the key through that had it
    # moved against what the payload said.
    set_area = bool(payload.get("set_area")) if "set_area" in payload else ("area_id" in payload)
    # An area asked for is an area spelled out, null included - null is "take it
    # out of every area", which is a thing to ask for. The key missing is nobody
    # asking, and read as null it took the device out of its area on a payload
    # that said nothing about areas at all.
    if set_area and "area_id" not in payload:
        raise RuntimeError("A move needs an area, or null to clear it")
    area_id = payload.get("area_id")

    base_url = os.getenv("HA_URL")
    token = os.getenv("HA_TOKEN")
    ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://") + "/api/websocket"

    ws = HomeAssistantWebSocket(ws_url, token)
    await ws.connect()

    try:
        # Ensure restructurer is loaded
        await init_client()
        await renamer_state["restructurer"].load_structure(ws)

        dependency_updater = DependencyUpdater(base_url, token)
        cached_states = await dependency_updater.get_states()
        captured = _capture_device_entity_naming(
            renamer_state["restructurer"],
            device_id,
            cached_states,
        )

        device_registry = DeviceRegistry(ws)

        # The area goes first: the device name and every entity name below is
        # built out of it, so a device that moves is named where it moved to.
        if set_area:
            # Where it is now, read before the write: the step below says the
            # device is somewhere it was not, and a move Home Assistant had
            # already made itself - by a user, by another client - is not that.
            # Said all the same, the interface told the user about a move that
            # nothing made.
            was_in = (renamer_state["restructurer"].devices.get(device_id) or {}).get("area_id")
            # Said before it is done: a write that raises left the log with no
            # step at all, so nothing said which operation the job failed on.
            # The log is the job's account of what it set out to do, not a
            # receipt that it succeeded - the failure is reported by the
            # exception, and tests/test_web_rename_job.py holds this order
            # down for both steps.
            ctx.log("AREA", f"{device_id} -> {area_id or 'no area'}")
            await device_registry.assign_area(device_id, area_id)
            # Said again once it is written, under a step of its own. The line
            # above says which operation a failure happened on; this one says
            # the move got through, and a rename failing after it leaves the
            # device somewhere it was not before - which the interface has to
            # be able to tell the user.
            if (area_id or None) != (was_in or None):
                ctx.log("MOVED", f"{device_id} is in {area_id or 'no area'}")

        z2m_sync: dict[str, Any] = {}
        if new_name is not None:
            # It answers with what it wrote or raises; there is no third answer
            # for a truth test to catch, and the test read as though there were.
            # What it raises is what fails the job, and the log above says which
            # steps had run - the area is left where it was moved to, since
            # writing it back is a second write that can fail in its own turn and
            # would take the device out of the area the user had just put it in.
            await device_registry.rename_device(device_id, new_name)
            # Said once it is written, as MOVED is: everything after this can
            # fail in its own turn, and without a step of its own the interface
            # could only tell "the rename never happened" from "it happened and
            # the entities did not" by the absence of entity steps - which a
            # device with no entities has as well. It then told the user the
            # rename had not happened while Home Assistant already carried the
            # new name, and the retry renamed a device that was named already.
            ctx.log("RENAMED", f"{device_id} is called {new_name}")

            # Align the Z2M friendly name with the new name (Z2M devices only, non-fatal)
            z2m_sync = await sync_z2m_name(device_registry, device_id, new_name)

        # The shared generator needs the updated device registry entry to render
        # the active entity ID and entity-name templates correctly.
        await renamer_state["restructurer"].load_structure(ws)

        # Update entities: rename ID + friendly name + update dependencies
        entities_updated = 0
        entities_failed = 0
        entities_skipped = 0
        dependencies_updated = 0
        references_by_hand = []

        logger.info("=== Starting entity rename after device rename ===")
        logger.info(f"Device ID: {device_id}")
        logger.info(f"New device name: {new_name}")

        entity_registry = EntityRegistry(ws)

        entity_changes = _plan_device_entity_changes(
            renamer_state["restructurer"],
            device_id,
            cached_states,
            captured,
        )
        # The templates are read once: they cannot change while the job runs.
        template_hash = renamer_state["naming_templates"].fingerprint()
        total = len(entity_changes)
        logger.info(f"Found {total} entities for device {device_id}")
        ctx.progress(0, total)
        processed = 0

        for old_entity_id, new_entity_id, new_friendly_name in entity_changes:
            logger.info(f"  {old_entity_id} -> {new_entity_id} ('{new_friendly_name}')")

            # Skip if nothing would change
            restructurer = renamer_state["restructurer"]
            entry = restructurer.entities[old_entity_id]
            current_name = shown_name(entry, restructurer.devices.get(entry.get("device_id") or ""))
            if new_entity_id == old_entity_id and new_friendly_name == current_name:
                logger.info("  Skipping - no changes needed")
                entities_skipped += 1
                processed += 1
                ctx.progress(processed, total, current=old_entity_id)
                continue

            try:
                # Rename entity (ID + friendly name)
                id_changed = new_entity_id != old_entity_id
                written = await entity_registry.rename_entity(
                    old_entity_id,
                    new_entity_id if id_changed else None,
                    new_friendly_name,
                    provenance=_provenance_note(captured.get(old_entity_id) or {}, template_hash),
                )
                if not (written or {}).get("verified"):
                    ctx.log("UNVERIFIED", f"{old_entity_id} -> {new_entity_id}: written, not read back")
                entities_updated += 1
                logger.info("  SUCCESS: Renamed entity")
                ctx.log("RENAME", f"{old_entity_id} -> {new_entity_id}")

                # Update dependencies if ID changed
                if id_changed:
                    dep_results = await dependency_updater.update_all_dependencies(
                        old_entity_id, new_entity_id, cached_states
                    )
                    dep_count = dep_results.get("total_success", 0)
                    dependencies_updated += dep_count
                    if dep_count > 0:
                        logger.info(f"  Updated {dep_count} dependencies")

                    # The YAML kept by hand is out of the API's reach: say where
                    # the old id is still written and what to write instead.
                    for one in out_of_reach(old_entity_id, new_entity_id):
                        references_by_hand.append(one)
                        ctx.log(
                            "BY_HAND",
                            f"{one['in_object'] or one['path']}"
                            f" - {one['path']}:{one['line']}"
                            f" - {one['replace']} -> {one['with']}",
                        )

            except Exception as e:
                entities_failed += 1
                logger.error(f"  FAILED: {e}")
                ctx.log("ERROR", f"{old_entity_id}: {e}")

            processed += 1
            ctx.progress(processed, total, current=old_entity_id)

        # Reload structure to reflect changes
        await renamer_state["restructurer"].load_structure(ws)

        logger.info("=== Entity rename complete ===")
        logger.info(
            f"Updated: {entities_updated}, Failed: {entities_failed}, "
            f"Skipped: {entities_skipped}, Dependencies: {dependencies_updated}"
        )

        # One of the two was asked for: the route refuses a payload that asks
        # for neither. Asked as "is not None", as the rename itself is above: a
        # name is a name whatever it says, and the two must answer the same
        # question or the message could say "moved" about a job that went on to
        # rename the device.
        if new_name is not None and set_area:
            message = f"Device moved and renamed to: {new_name}"
        elif new_name is not None:
            message = f"Device renamed to: {new_name}"
        else:
            message = "Device moved"
        if entities_updated > 0:
            message += f" ({entities_updated} entities"
            if dependencies_updated > 0:
                message += f", {dependencies_updated} dependencies"
            message += " updated)"
        if entities_failed > 0:
            message += f" ({entities_failed} failed)"

        return {
            "success": True,
            "message": message,
            "entities_updated": entities_updated,
            "entities_failed": entities_failed,
            "dependencies_updated": dependencies_updated,
            "references_by_hand": references_by_hand,
            "z2m_synced": z2m_sync.get("synced"),
            "z2m_failed": (z2m_sync.get("error") if z2m_sync.get("supported") and not z2m_sync.get("synced") else None),
        }

    finally:
        await ws.disconnect()


renamer_state["worker"].register("rename_device", rename_device_handler)


@entities.route("/api/sync_z2m_name", methods=["POST"])
def sync_z2m_name_request():
    """Gleicht den Z2M-friendly_name eines Geräts an seinen HA-Namen an (kein HA-Rename).

    Heißt nicht wie die Funktion aus ``z2m``: gleiche Namen würden den Import
    für das ganze Modul überdecken, und jeder Aufruf landete bei dieser View.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_sync_z2m_name_request_async())
    finally:
        loop.close()


async def _sync_z2m_name_request_async():
    data = request.json or {}
    device_id = data.get("device_id")
    if not device_id:
        return jsonify({"error": "device_id required"}), 400
    token = os.getenv("HA_TOKEN")
    ws = HomeAssistantWebSocket(ws_url(), token)
    await ws.connect()
    try:
        await renamer_state["restructurer"].load_structure(ws)
        device = renamer_state["restructurer"].devices.get(device_id)
        if not device:
            return jsonify({"error": "Unknown device"}), 404
        ha_name = device_name(device)
        device_registry = DeviceRegistry(ws)
        result = await sync_z2m_name(device_registry, device_id, ha_name)
        if not result.get("supported"):
            return jsonify({"success": False, "supported": False, "message": "Not a Z2M device"}), 400
        if result.get("error"):
            return jsonify({"success": False, "error": result["error"]}), 500
        return jsonify({"success": True, "synced": result.get("synced"), "name": ha_name})
    finally:
        await ws.disconnect()


# === New API Endpoints for Hierarchy and Type Mappings ===
