"""Wire-level facts about a tool call, shared by the stream and dispatch layers.

Both the streaming assembler and the validator need the same two answers: which
keys the runtime owns (everything else is provider payload carried verbatim),
and whether a provider field carries any information at all.  Keeping them here
— a leaf module with no imports — stops the stream layer from depending on the
tool-dispatch layer just to read a constant.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


# Wire keys the runtime itself owns; everything else on a tool call is a
# provider-specific field kept opaque for replay.
RUNTIME_CALL_KEYS = frozenset({"id", "type", "function", "index"})


def is_blank(value: Any) -> bool:
    """Whether a provider field carries no information, recursively.

    Gateways repeat fields across chunks and sometimes resend them empty
    (``"id": ""``, ``"extra_content": {"google": {}}``).  A blank value must
    never replace a real one, so the check has to see through nesting: an
    object whose every leaf is blank is blank too.  ``False`` and ``0`` are
    real values, not blanks.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, Mapping):
        return all(is_blank(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(is_blank(item) for item in value)
    return False


__all__ = ["RUNTIME_CALL_KEYS", "is_blank"]
