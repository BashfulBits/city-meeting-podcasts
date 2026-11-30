"""Search-page body filter and participant line (review/63 steps 4-5), no network."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from citypods.site import render_search_page

HTML = render_search_page({"site_title": "T", "site_description": "D"}, "https://e.test")


def _function(name: str) -> str:
    start = HTML.index(f"function {name}(")
    depth, i = 0, HTML.index("{", start)
    for j in range(i, len(HTML)):
        depth += {"{": 1, "}": -1}.get(HTML[j], 0)
        if depth == 0:
            return HTML[start : j + 1]
    raise AssertionError(name)


def _node(expr: str):
    code = f"{_function('docMatchesBody')}\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_body_filter_is_additive_union():
    joint = {"body": "Joint", "participants": [{"body_id": "pz", "label": "P&Z"}]}
    assert _node(f"docMatchesBody({json.dumps(joint)}, 'Joint')") is True  # own label kept
    assert _node(f"docMatchesBody({json.dumps(joint)}, 'P&Z')") is True  # participant adds
    assert _node(f"docMatchesBody({json.dumps(joint)}, 'Council')") is False
    plain = {"body": "Council"}  # no participants: behaves exactly as before
    assert _node(f"docMatchesBody({json.dumps(plain)}, 'Council')") is True
    assert _node(f"docMatchesBody({json.dumps(plain)}, 'P&Z')") is False


def test_page_filters_by_participants_and_dedups_by_uid():
    assert "!docMatchesBody(doc, body.value)" in HTML
    assert "byUid.set(doc.uid, row)" in HTML
    assert 'aria-live="polite"' in HTML
