"""Back-compat shim — entity extraction moved to top-level entities.py.

It is needed outside the routes package (profile feeder, resonance digest),
and importing anything under routes/ drags in the whole Flask blueprint
registry via routes/__init__. Route modules keep importing from here.
"""

from entities import (  # noqa: F401
    CA_SOL_BLOCKLIST,
    RE_CA_EVM,
    RE_CA_SOL,
    RE_HANDLE,
    RE_TICKER,
    harvest_entities_from_text,
    harvest_from_summary_json,
)
