"""Fixed renderings reproduce word wrapping independently of the installed Word fonts."""
from pathlib import Path

import pytest

import visdiff as v


@pytest.mark.parametrize("layout", ["narrow", "wide", "linux"])
def test_compact_table_replacement_does_not_move_unchanged_cell_words(tmp_path, layout):
    data = Path(__file__).parent / "data"
    result = v.compare(str(data / f"compact-wrapped-{layout}-before.pdf"),
                       str(data / f"compact-wrapped-{layout}-after.pdf"), tmp_path)
    assert [(c.kind, v.text(result.a, c.a), v.text(result.b, c.b)) for c in result.changes] == [
        ("replaced", "Remove", "Retain")]
    assert len(result.places) == 1
    for side, doc in (("a", result.a), ("b", result.b)):
        place = result.places[0]
        boxes = place.regions[side] + [(p, box) for p, _, box in place.context.get(side, [])]
        visible = " ".join(word.text for word in doc.words if any(word.page == p and
                           box[0] <= word.box[0] and box[1] <= word.box[1] and
                           word.box[2] <= box[2] and word.box[3] <= box[3] for p, box in boxes))
        for phrase in ("Table 1.", "Cooling system operating limits", "Housing temperature above 80 degrees Celsius",
                       "motor housing and replace the seal."):
            assert phrase in visible
