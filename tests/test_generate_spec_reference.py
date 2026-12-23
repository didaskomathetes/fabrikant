"""Type column of the generated spec reference (``scripts/generate-spec-reference.py``)."""

from __future__ import annotations

import pytest
from helpers import load_script

reference = load_script("generate-spec-reference.py", "generate_spec_reference")


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string"}, "string"),
        ({"type": ["string", "number"]}, "string / number"),
        ({"type": ["array", "object"], "items": {"type": "string"}}, "list of string / object"),
    ],
)
def test_a_list_of_types_names_every_alternative(schema, expected):
    assert reference._type_of(schema) == expected
