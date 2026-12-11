"""dashboard.name: the dashboard shows another name in place of "Sellbird"."""
import pytest
from pydantic import ValidationError

from sellbird import dashboard
from sellbird.config import DashboardConfig


def test_blank_name_leaves_text_alone():
    text = "<title>Sellbird</title> loadSellbirdStatus()"
    assert dashboard._branded(text, "") == text


def test_name_replaces_whole_words_only():
    text = "document.title = 'Sellbird'; loadSellbirdStatus(); Sellbird's Outbox; startSellbird()"
    out = dashboard._branded(text, "Example Prospector")
    assert out == ("document.title = 'Example Prospector'; loadSellbirdStatus(); "
                   "Example Prospector's Outbox; startSellbird()")


def test_served_index_uses_name(monkeypatch):
    monkeypatch.setattr(dashboard, "_display_name", lambda: "Example Prospector")
    import asyncio
    html = asyncio.run(dashboard.dashboard())
    assert "Example Prospector" in html
    assert "<title>Sellbird" not in html
    assert '<span class="logo-text">Example Prospector</span>' in html
    assert 'class="logo"' not in html


def test_served_js_uses_name_and_css_does_not(monkeypatch):
    monkeypatch.setattr(dashboard, "_display_name", lambda: "Example Prospector")
    import asyncio
    js = asyncio.run(dashboard.static_file("app.js")).body.decode()
    css = asyncio.run(dashboard.static_file("app.css")).body.decode()
    assert "Example Prospector" in js and "loadSellbirdStatus" in js
    assert "Example Prospector" not in css


def test_name_is_tidied_and_checked():
    assert DashboardConfig(name="  Example   Prospector ").name == "Example Prospector"
    for bad in ("a<b", "it's", 'say "hi"', "x" * 41, "back\\slash"):
        with pytest.raises(ValidationError):
            DashboardConfig(name=bad)
