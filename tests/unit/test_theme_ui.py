"""Synthetic checks for the theme script, its route and the shared page shell."""

import re
from pathlib import Path
from urllib.request import urlopen

import pytest
from test_local_sync import service
from test_personal_clinical import request as asgi_request

from api.local_sync import DEFAULT_CSP, create_app, create_profile

UI = Path(__file__).resolve().parents[2] / "src" / "api"
PAGES = (
    "sync_ui.html", "clinical_ui.html", "profile_ui.html", "panels_ui.html", "research_ui.html",
    "workout_ui.html", "health_page.html", "medicines_ui.html", "timeline_ui.html",
    "nutrition_ui.html", "askme_ui.html", "system_ui.html",
)
# Every page lists every destination, in this order, with these names (HEALTH-08, EXT-24,
# ASKME-11 and CONT-10b).
NAVIGATION = (
    ("/#overview", "Overview"),
    ("/health", "Health stats"),
    ("/#cardiovascular", "Cardiovascular"),
    ("/panels", "Blood panels"),
    ("/#training", "Training"),
    ("/#sleep", "Sleep"),
    ("/#body-composition", "Body composition"),
    ("/nutrition", "Nutrition"),
    ("/records", "Medical records"),
    ("/timeline", "Timeline"),
    ("/medicines", "Medicines"),
    ("/research", "Research"),
    ("/askme", "Ask me"),
    ("/#data-sources", "Data sources"),
    ("/profile", "Profile"),
    ("/system", "System"),
)
# The link each page marks with aria-current="page". The workout page sits under Training.
CURRENT = {
    "sync_ui.html": "/#overview",
    "clinical_ui.html": "/records",
    "profile_ui.html": "/profile",
    "panels_ui.html": "/panels",
    "research_ui.html": "/research",
    "workout_ui.html": "/#training",
    "health_page.html": "/health",
    "medicines_ui.html": "/medicines",
    "timeline_ui.html": "/timeline",
    "nutrition_ui.html": "/nutrition",
    "askme_ui.html": "/askme",
    "system_ui.html": "/system",
}


def navigation_links(page):
    """(href, text, aria-current) for each link in the shared sidebar navigation."""
    start = page.index('class="health-category-links"')
    block = page[start:page.index("</nav>", start)]
    return re.findall(r'<a href="([^"]+)"( aria-current="page")?>([^<]+)</a>', block)


@pytest.fixture
def owner_app(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    return create_app(home, config, owner=True)


def test_theme_script_is_served_with_the_dashboard_headers(owner_app):
    with (
        service(owner_app) as port,
        urlopen(f"http://127.0.0.1:{port}/theme.js", timeout=5) as response,
    ):
        assert response.headers.get_content_type() == "text/javascript"
        assert response.headers["X-Content-Type-Options"] == "nosniff"
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers.get_all("Content-Security-Policy") == [DEFAULT_CSP]
        assert response.read() == (UI / "theme_ui.js").read_bytes()


def test_receiver_does_not_serve_the_theme_script(tmp_path):
    home = tmp_path / "sync"
    config = create_profile(home, "127.0.0.1/32", 8743)
    receiver = create_app(home, config)
    assert asgi_request(receiver, "GET", "/theme.js", headers={"host": "127.0.0.1"})[0] == 404


@pytest.mark.parametrize("name", PAGES)
def test_every_page_applies_the_theme_before_its_styles(name):
    page = (UI / name).read_text(encoding="utf-8")
    head = page[: page.index("</head>")]
    # A blocking script in <head>, ahead of the stylesheet, so the theme is set before paint.
    script = head.index('<script src="/theme.js"></script>')
    assert script < head.index('<link rel="stylesheet" href="/health-ui.css">')
    # No inline scripts or event handler attributes: the CSP allows neither.
    assert "<script>" not in page
    assert not re.search(r"<[^>]+\son[a-z]+=", page)


@pytest.mark.parametrize("name", PAGES)
def test_every_page_links_to_every_page_and_marks_only_itself(name):
    page = (UI / name).read_text(encoding="utf-8")
    links = navigation_links(page)
    assert tuple((href, text) for href, _, text in links) == NAVIGATION
    assert [href for href, current, _ in links if current] == [CURRENT[name]]
    # The only aria-current on the page is the navigation one.
    assert page.count('aria-current="page"') == 1


def test_navigation_covers_every_page_once():
    # Every page file is checked, and every separate page in the navigation has its file here.
    assert set(CURRENT) == set(PAGES)
    hrefs = [href for href, _ in NAVIGATION]
    assert len(set(hrefs)) == len(hrefs)
    assert {href for href in hrefs if not href.startswith("/#")} == {
        href for href in CURRENT.values() if not href.startswith("/#")
    }


def test_theme_script_has_an_icon_for_every_navigation_link():
    script = (UI / "theme_ui.js").read_text(encoding="utf-8")
    block = script[script.index("const destinations = {"):]
    block = block[:block.index("\n  }\n")]
    destinations = re.findall(r'"([^"]+)": \["(\w+)", "(\w+)"\]', block)
    assert tuple(href for href, _, _ in destinations) == tuple(href for href, _ in NAVIGATION)
    icons = script[script.index("const icons = {"):script.index("const destinations = {")]
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    for href, category, icon in destinations:
        assert re.search(rf"\n    {icon}: \[", icons), (href, icon)
        assert f'[data-category="{category}"] {{' in css, (href, category)
    # The design maps Health stats to the neutral category (HEALTH_PAGE_AND_CHAT, navigation).
    assert ("/health", "neutral", "stats") in destinations


@pytest.mark.parametrize("name", PAGES)
def test_every_page_has_the_same_shell(name):
    page = (UI / name).read_text(encoding="utf-8")
    assert 'class="health-menu-toggle" aria-expanded="false" aria-controls="health-nav-panel" hidden' in page
    assert 'id="health-nav-panel"' in page
    choices = re.findall(r'data-theme-choice="(\w+)" aria-pressed="false">(\w+)<', page)
    assert choices == [("auto", "Auto"), ("light", "Light"), ("dark", "Dark")]
    assert 'class="health-theme-switch" role="group" aria-labelledby="health-theme-label"' in page


def test_every_page_is_on_the_design_system():
    for name in ("clinical_ui.html", "profile_ui.html", "panels_ui.html", "research_ui.html"):
        page = (UI / name).read_text(encoding="utf-8")
        assert '<body class="health-page">' in page, name
        assert "legacy-skin" not in page, name
    assert '<body class="overview">' in (UI / "sync_ui.html").read_text(encoding="utf-8")
    # The dark-theme bridge for the old page styles is gone.
    assert "legacy-skin" not in (UI / "health_ui.css").read_text(encoding="utf-8")


def test_theme_script_builds_the_dom_without_markup_strings():
    script = (UI / "theme_ui.js").read_text(encoding="utf-8")
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in script
    # The stored value is a UI preference with three allowed values.
    assert '"personal-health:theme:v1"' in script
    assert 'const choices = ["auto", "light", "dark"]' in script
    assert "prefers-color-scheme: dark" in script


def test_stylesheet_defines_both_themes_and_keeps_the_old_token_names():
    css = (UI / "health_ui.css").read_text(encoding="utf-8")
    assert ':root[data-theme="dark"] {' in css and "prefers-reduced-motion: reduce" in css
    for name in ("--ink", "--muted", "--green", "--mint", "--paper", "--line", "--deep", "--white", "--shadow"):
        assert re.search(rf"\n  {name}: var\(--", css), name
    assert "@import" not in css and "url(" not in css and "@font-face" not in css
