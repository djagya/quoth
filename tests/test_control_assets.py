"""Static guardrails for the memory page; browser usability is checked by hand."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "web/memory-page"


def test_standalone_page_and_inert_rendering():
    script = (ROOT / "boot.js").read_text()
    style = (ROOT / "control.css").read_text()
    # Five views, no retrieval lab (its routes are gone from the server, so the page must not call them).
    assert "const NAV = [['Overview', 'home'], ['Review', 'quill'], ['Memories', 'book'], ['Core', 'candle'], ['Ask', 'search']];" in script
    for gone in ("Pipeline", "Playground", "/lab/", "Snapshots & freshness", "Refresh history"):
        assert gone not in script and gone not in style, gone
    assert "Sera" not in script + style  # the public page says "the assistant"
    assert "textContent" in script and "innerHTML" not in script
    assert "localStorage" not in script and "sessionStorage" not in script
    assert "const P = '/api/memory/v1';" in script
    assert "prefers-reduced-motion" in style and "max-width:767px" in style
    # No WebUI host left: no extension registration, launcher or modal dialog.
    for retired in ("hermesExt", "quoth-launcher", "aria-modal", "/api/extensions/"):
        assert retired not in script and retired not in style


def test_no_network_assets_and_a_size_budget():
    """The page's CSP is self only: no remote fonts, scripts or images, no inline style element."""
    script = (ROOT / "boot.js").read_text()
    style = (ROOT / "control.css").read_text()
    # The only URL is the SVG namespace, which is never fetched.
    assert re.findall(r"https?://[^'\"\s)]+", script) == ["http://www.w3.org/2000/svg"]
    assert not re.search(r"https?://|@import|@font-face|url\(", style)
    assert "createElementNS" in script and "<svg" not in script
    assert "setAttribute('style'" not in script  # CSP blocks style attributes; CSSOM .style is allowed
    assert "console." not in script  # no memory text in logs
    # Light and dark follow the operating system.
    assert "prefers-color-scheme: dark" in style and "data-scheme" not in style + script
    assert len(script.encode()) + len(style.encode()) < 160_000


def test_preview_harness_is_not_shipped():
    """The synthetic preview lives under tests/, outside the page directory the wheel ships."""
    assert {p.name for p in ROOT.iterdir()} == {"index.html", "boot.js", "control.css"}
