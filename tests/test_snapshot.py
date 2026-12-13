"""Unit tests for the pure snapshot helpers (no browser required)."""

from __future__ import annotations

import pytest

from browserhitch.snapshot import (
    build_snapshot,
    normalize_ref,
    ref_selector,
    render_nodes_text,
)

SAMPLE_NODES = [
    {"ref": "e1", "role": "heading", "name": "Browserhitch Fixture App", "value": None, "depth": 1},
    {"ref": "e2", "role": "textbox", "name": "Your name", "value": "", "depth": 3},
    {
        "ref": "e3",
        "role": "checkbox",
        "name": "Subscribe",
        "value": None,
        "depth": 3,
        "checked": False,
    },
    {"ref": "e4", "role": "button", "name": "Add greeting", "value": None, "depth": 3},
]


@pytest.mark.parametrize("raw,expected", [("@e1", "e1"), ("e1", "e1"), ("  @e42 ", "e42")])
def test_normalize_ref_accepts_valid(raw: str, expected: str) -> None:
    assert normalize_ref(raw) == expected


@pytest.mark.parametrize("bad", ["", "e", "x1", "1", "@", "e1; DROP TABLE", "e1 e2", "@@e1"])
def test_normalize_ref_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError, match="invalid ref|expected a snapshot ref"):
        normalize_ref(bad)


def test_normalize_ref_rejects_non_string() -> None:
    with pytest.raises(ValueError, match="must be a string"):
        normalize_ref(7)  # type: ignore[arg-type]


def test_ref_selector_is_attribute_selector() -> None:
    assert ref_selector("@e5") == '[data-bh-ref="e5"]'
    assert ref_selector("e5") == '[data-bh-ref="e5"]'


def test_build_snapshot_assigns_display_refs() -> None:
    snap = build_snapshot("http://x/index.html", "Title", SAMPLE_NODES, max_chars=8000)
    assert snap.url == "http://x/index.html"
    assert snap.title == "Title"
    assert snap.ref_set() == {"@e1", "@e2", "@e3", "@e4"}
    assert not snap.truncated
    button = next(n for n in snap.nodes if n.ref == "@e4")
    assert button.role == "button"
    assert button.name == "Add greeting"


def test_build_snapshot_normalizes_value_and_checked() -> None:
    snap = build_snapshot("u", "t", SAMPLE_NODES, max_chars=8000)
    textbox = next(n for n in snap.nodes if n.ref == "@e2")
    checkbox = next(n for n in snap.nodes if n.ref == "@e3")
    assert textbox.value == ""  # empty string preserved, not None
    assert checkbox.value is None
    assert checkbox.checked is False


def test_build_snapshot_truncates_to_budget() -> None:
    snap = build_snapshot("u", "t", SAMPLE_NODES, max_chars=20)
    assert snap.truncated
    assert len(snap.text) == 20


def test_render_text_shape() -> None:
    snap = build_snapshot("u", "t", SAMPLE_NODES, max_chars=8000)
    text = render_nodes_text(snap.nodes)
    lines = text.splitlines()
    assert lines[0] == '- heading "Browserhitch Fixture App" @e1'
    # The button line carries its ref and name.
    assert any(line.strip() == '- button "Add greeting" @e4' for line in lines)
    # The checkbox renders its unchecked flag.
    assert any("unchecked" in line for line in lines)


def _node(i: int, role: str, name: str, in_view: bool) -> dict:
    return {"ref": f"e{i}", "role": role, "name": name, "depth": 0, "in_view": in_view}


def test_truncation_keeps_onscreen_interactive_first_in_document_order() -> None:
    long = "x" * 60
    raw = [
        _node(1, "paragraph", long, False),  # off-screen text: dropped first
        _node(2, "button", "Off-screen buy", False),
        _node(3, "paragraph", long, True),
        _node(4, "link", "On-screen next", True),
    ]
    snap = build_snapshot("u", "t", raw, max_chars=115)  # room for one line + footer
    assert snap.truncated
    assert len(snap.text) <= 115
    lines = snap.text.splitlines()
    assert lines[0] == '- link "On-screen next" @e4'  # interactive on-screen kept
    assert "Off-screen buy" not in snap.text and long not in snap.text
    assert "more elements not shown" in lines[-1] and "find(text)" in lines[-1]
    assert len(snap.nodes) == 4  # the full node list is kept for find()


def test_truncated_text_preserves_document_order() -> None:
    raw = [_node(i, "link", f"Link {i}", True) for i in range(1, 40)]
    snap = build_snapshot("u", "t", raw, max_chars=300)
    refs = [int(line.rsplit("@e", 1)[1]) for line in snap.text.splitlines()[:-1]]
    assert refs == sorted(refs) and refs[0] == 1


def test_mcp_snapshot_has_no_duplicate_refs_list_and_find_searches_all_nodes() -> None:
    from browserhitch.mcp_server import _find_dict, _snapshot_dict

    raw = [_node(i, "link", f"Item {i}", i < 3) for i in range(1, 400)]
    snap = build_snapshot("u", "t", raw, max_chars=500)
    out = _snapshot_dict(snap)
    assert set(out) == {"url", "title", "truncated", "text"}
    assert "Item 399" not in out["text"]
    found = _find_dict(snap, "item 399")
    assert found["matches"] == 1 and found["text"] == '- link "Item 399" @e399'


def test_truncation_never_exceeds_budget_or_loses_footer_with_deep_indentation() -> None:
    raw = [{"ref": "e1", "role": "heading", "name": "Top", "depth": 1, "in_view": True}]
    raw += [
        {"ref": f"e{i}", "role": "link", "name": f"Link {i}", "depth": 15, "in_view": True}
        for i in range(2, 400)
    ]
    snap = build_snapshot("u", "t", raw, max_chars=2000)
    assert snap.truncated and len(snap.text) <= 2000
    assert snap.text.splitlines()[-1].startswith("- [") and "find(text)" in snap.text
