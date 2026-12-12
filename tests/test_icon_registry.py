"""Shared icon contract: no duplicate legacy symbols or stale static sprite URLs."""
import re
from pathlib import Path
from xml.etree import ElementTree

STATIC = Path(__file__).resolve().parents[1] / "src" / "sql_agent" / "static"


def test_shared_sprite_contract():
    sprite = ElementTree.parse(STATIC / "icons" / "sprite.svg").getroot()
    ids = [node.attrib["id"] for node in sprite if node.tag.endswith("symbol")]
    assert len(ids) == len(set(ids))
    assert {"icon-table", "icon-chart", "icon-code", "icon-source",
            "icon-evaluation", "icon-settings", "icon-panel",
            "icon-sidebar-collapse", "icon-sidebar-expand"} <= set(ids)
    retired = {"icon-brand", "icon-sidebar-toggle", "icon-sidebar-source",
               "icon-sidebar-evaluation", "icon-sidebar-settings",
               "icon-inspector-results", "icon-inspector-charts",
               "icon-inspector-sql", "icon-analysis-panel"}
    assert not retired.intersection(ids)
    versions = set()
    for path in [*STATIC.rglob("*.html"), *STATIC.rglob("*.js")]:
        source = path.read_text(encoding="utf-8")
        assert "datalens-logo.png" not in source, path
        versions.update(re.findall(r"sprite\.svg\?v=([\d.]+)", source))
        for symbol in re.findall(r"sprite\.svg\?v=[\d.]+#(icon-[\w-]+)", source):
            assert symbol in ids, (path, symbol)
        for name in re.findall(r"createIcon\(['\"]([\w-]+)['\"]", source):
            assert "icon-" + name in ids, (path, name)
    assert len(versions) == 1, versions
    assert not (STATIC / "icons" / "datalens-logo.png").exists()
    assert (STATIC / "icons" / "datalens-logo.svg").is_file()


def test_search_icon_matches_approved_geometry():
    sprite = ElementTree.parse(STATIC / "icons" / "sprite.svg").getroot()
    search = next(node for node in sprite if node.get("id") == "icon-search")
    assert search.get("viewBox") == "0 0 24 24"
    assert [(node.tag.rsplit("}", 1)[-1], node.attrib) for node in search] == [
        ("circle", {"cx": "11", "cy": "11", "r": "7.5"}),
        ("path", {"d": "m20.5 20.5-4.15-4.15"}),
        ("path", {"d": "M7.5 11a3.5 3.5 0 0 1 3.5-3.5", "stroke-opacity": "0.45"}),
    ]


def test_every_static_search_input_has_shared_leading_icon():
    for path in STATIC.glob("*.html"):
        source = path.read_text(encoding="utf-8")
        inputs = re.findall(r'<input\b[^>]*\btype="search"[^>]*>', source)
        wrapped = re.findall(
            r'<(?:div|label)\b[^>]*class="[^"]*\bsearch-field\b[^"]*"[^>]*>\s*'
            r'<svg\b[^>]*class="[^"]*\bsearch-icon\b[^"]*"[^>]*>\s*'
            r'<use\b[^>]*href="/static/icons/sprite\.svg\?v=[\d.]+#icon-search"[^>]*>'
            r'\s*</use>\s*</svg>\s*(<input\b[^>]*\btype="search"[^>]*>)',
            source,
        )
        assert sorted(wrapped) == sorted(inputs), path
