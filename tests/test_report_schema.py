import json

import pytest
from fastmcp.exceptions import ToolError

from report_schema import SCHEMAS, _size, report_schema

FULL = json.loads((SCHEMAS / "data_model_schema.json").read_text(encoding="utf-8"))["properties"]


def test_outline_is_small_and_points_at_every_big_section():
    outline = report_schema()
    assert _size(outline) < 40_000
    data = outline["properties"]["record"]["properties"]["data"]
    assert "definitions" in data and list(data["properties"]) == list(FULL)
    omitted = [name for name, section in data["properties"].items() if "omitted" in section]
    assert "features" in omitted and "loan" in omitted
    # Everything not omitted is sent whole, so the outline plus the omitted sections is the full schema.
    assert all(data["properties"][name] == FULL[name] for name in FULL if name not in omitted)


def test_every_section_fits_in_one_reply():
    assert all(_size(report_schema([name])) < 45_000 for name in FULL)


def test_sections_returns_the_fields_inside():
    assert report_schema(["loan", "features"]) == {"properties": {"loan": FULL["loan"], "features": FULL["features"]}}


def test_unknown_section_names_the_real_ones():
    with pytest.raises(ToolError, match="Unknown sections: nope.*features"):
        report_schema(["loan", "nope"])
