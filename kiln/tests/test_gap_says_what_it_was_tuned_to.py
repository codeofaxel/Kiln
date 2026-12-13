"""A moving joint's gap says what it was tuned to in the servers' words, or
says nothing about a printer."""

from __future__ import annotations

from kiln import _pro_assembly_bridge as bridge


def test_the_served_sentence_is_read_as_given():
    assert bridge._said({"said": "tuned to   this printer"}) == "tuned to this printer"


def test_no_sentence_is_no_claim():
    for block in (None, {}, {"said": None}, "tuned to this printer", {"level": "model"}):
        assert bridge._said(block) == ""
    gap = bridge.ServedGap(
        recommended_mm=0.3, modeled_quantity="", confidence="", binding_term="",
        expected_as_printed_mm=0.2, mating="pin_in_bore",
    )
    assert gap.tuned_to_said == ""


def test_the_free_screw_hole_line_names_no_printer():
    import inspect

    from kiln import assembly

    source = inspect.getsource(assembly)
    assert "not tuned to a printer" in source
    assert "not tuned to this printer" not in source
    assert "derived for this printer" not in source
