"""The record schema that `get_report_schema` returns, as a short outline or section by section.

The whole schema is about 170 KB, more than some clients pass to the model in one tool result,
so the big parts of `record.data` are only sent when asked for by name.
"""

import json
from pathlib import Path

from fastmcp.exceptions import ToolError

SCHEMAS = Path(__file__).parent / "schemas"
# Sections of `record.data` larger than this are left out of the outline.
OUTLINE_SECTION_BYTES = 1000


def _size(value) -> int:
    return len(json.dumps(value, separators=(",", ":")))


def report_schema(sections: list[str] | None = None) -> dict:
    data = json.loads((SCHEMAS / "data_model_schema.json").read_text(encoding="utf-8"))
    properties = data["properties"]

    if sections:
        unknown = sorted(set(sections) - properties.keys())
        if unknown:
            raise ToolError(f"Unknown sections: {', '.join(unknown)}. The sections are: {', '.join(properties)}.")
        return {"properties": {name: properties[name] for name in sections}}

    for name, section in properties.items():
        size = _size(section)
        if size > OUTLINE_SECTION_BYTES:
            properties[name] = {
                **{key: section[key] for key in ("title", "type", "description") if key in section},
                "omitted": f'{size} bytes. Call get_report_schema(sections=["{name}"]) for the fields inside.',
            }
    parent = json.loads((SCHEMAS / "parent.json").read_text(encoding="utf-8"))
    parent["properties"]["record"]["properties"]["data"] = data
    return parent
