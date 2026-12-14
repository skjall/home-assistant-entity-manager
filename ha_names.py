"""How Home Assistant turns a registry entry into the name it shows.

The one place this add-on knows that rule. Home Assistant changed it in
2026.12 (entity registry 1.24): the device name is now put in front of every
entity of a device, a name set by hand included, and the stored names lost the
device name they used to carry. A registry that knows this hands out
``next_name_part`` with every entry, which older ones do not.

Two questions are answered here and nowhere else: what Home Assistant shows
for an entry (``shown_name``), and what has to be stored so that it shows a
given name (``name_to_store``).
"""

from typing import Any, Mapping, Optional


class NameNotStorable(Exception):
    """Home Assistant cannot be made to show this name for this entity."""


def composes_device_name(entry: Mapping[str, Any]) -> bool:
    """Whether Home Assistant puts the device name in front of the stored name."""
    return "next_name_part" in (entry or {})


def device_name(device: Optional[Mapping[str, Any]]) -> str:
    """The name Home Assistant uses for a device."""
    if not device:
        return ""
    return device.get("name_by_user") or device.get("name") or ""


def _without_prefix(name: Optional[str], prefix: str) -> Optional[str]:
    """Home Assistant's own unprefixing of a supplied name; None where it does not apply."""
    if not name or not prefix:
        return None
    folded_prefix = prefix.casefold()
    candidate = name[: len(folded_prefix)]
    end = len(candidate)
    if not candidate.casefold().startswith(folded_prefix):
        return None
    # A character can fold to more than one ("ß" to "ss"): walk back until the
    # name's own characters cover the prefix exactly, as Home Assistant does.
    surplus = len(candidate.casefold()) - len(folded_prefix)
    while surplus > 0:
        end -= 1
        surplus -= len(name[end].casefold())
    if surplus < 0:
        return None
    rest = name[end:]
    stripped = rest.lstrip(" -:")
    if not stripped:
        return ""
    if len(stripped) == len(rest):
        # No separator: "Lampe" is not "Lamp" plus something.
        return None
    first_word = stripped.partition(" ")[0]
    return stripped if not first_word.islower() else stripped[0].upper() + stripped[1:]


def shown_name(entry: Mapping[str, Any], device: Optional[Mapping[str, Any]]) -> str:
    """The name Home Assistant shows for this entity.

    Worked out from the registry alone, the same way everywhere: the list, the
    comparison before a write and the write itself must agree on it, and not
    every one of them has the entity's state to hand.
    """
    entry = entry or {}
    name = entry.get("name")
    original = entry.get("original_name")
    prefix = device_name(device) if entry.get("device_id") else ""
    if composes_device_name(entry):
        entity_part = name
        if entity_part is None:
            unprefixed = _without_prefix(original, prefix)
            entity_part = unprefixed if unprefixed is not None else original
        return " ".join(part for part in (prefix, entity_part) if part)
    if name:
        return name
    if entry.get("has_entity_name") and prefix:
        return " ".join(part for part in (prefix, original) if part)
    return original or ""


def name_to_store(full_name: str, entry: Mapping[str, Any], device: Optional[Mapping[str, Any]]) -> str:
    """What to store so that Home Assistant shows ``full_name``.

    Where Home Assistant adds the device name itself, only what follows it is
    stored; storing the whole name would show the device name twice. A name
    that does not begin with the device name cannot be shown at all - Home
    Assistant offers no way to put anything before the device name - and is
    refused with the reason rather than written as something else. "" means
    store nothing.
    """
    if not full_name or not composes_device_name(entry):
        return full_name
    prefix = device_name(device) if (entry or {}).get("device_id") else ""
    if not prefix:
        return full_name
    if full_name.startswith(prefix + " "):
        return full_name[len(prefix) + 1 :]
    if shown_name({**(entry or {}), "name": None}, device) == full_name:
        # What Home Assistant shows with nothing stored is the name wanted -
        # the device name alone, where the entity supplies nothing more.
        return ""
    raise NameNotStorable(
        f"Home Assistant puts the device name {prefix!r} in front of every name of this entity, "
        f"so it cannot show {full_name!r}"
    )
