"""The dashboard page works under a policy that allows scripts only from its own address."""

import hashlib
import json
from html.parser import HTMLParser
from pathlib import Path

import pytest

from test_app import _build_app

STATIC = Path(__file__).resolve().parent.parent / "billing_service" / "static"
PAGES = [("/billing", "customer", "user"), ("/billing/admin", "admin", "admin")]


class Page(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.scripts, self.styles, self.handlers, self.values = [], [], [], None
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.handlers += [name for name in attrs if name.startswith("on")]
        if tag == "script":
            self.scripts.append(attrs.get("src"))
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.styles.append(attrs.get("href"))
        if tag == "body":
            self.values = json.loads(attrs.get("data-dashboard", "{}"))


def _page(monkeypatch, path, role, user="alice"):
    client = _build_app(monkeypatch).test_client()
    response = client.get(path, headers={"X-Debug-User": user, "X-Debug-Role": role})
    assert response.status_code == 200
    return client, Page(response.get_data(as_text=True))


@pytest.mark.parametrize("path, kind, role", PAGES)
def test_page_has_no_inline_script(monkeypatch, path, kind, role):
    _, page = _page(monkeypatch, path, role)

    assert len(page.scripts) == 1 and page.scripts[0].startswith("/billing/assets/dashboard.js?v=")
    assert page.handlers == []


@pytest.mark.parametrize("path, kind, role", PAGES)
def test_page_hands_its_own_address_for_data_to_the_script(monkeypatch, path, kind, role):
    _, page = _page(monkeypatch, path, role)

    assert page.values["kind"] == kind
    assert page.values["endpoints"]["data"] == f"/api/billing/dashboard/{kind}"
    assert page.values["export_prefix"] == f"neuralmimicry-billing-{kind}"


def test_values_with_special_characters_stay_inside_the_attribute(monkeypatch):
    name = """o'neil" onload="x" ><script>y</script>&amp;\\"""
    _, page = _page(monkeypatch, "/billing", "user", user=name)

    assert page.values["identity"]["user"] == name
    assert page.handlers == [] and len(page.scripts) == 1


def test_file_addresses_change_with_the_content(monkeypatch):
    client, page = _page(monkeypatch, "/billing", "user")

    for address, name in ((page.scripts[0], "dashboard.js"), (page.styles[0], "dashboard.css")):
        content = (STATIC / name).read_bytes()
        assert address == f"/billing/assets/{name}?v={hashlib.sha256(content).hexdigest()[:12]}"
        assert client.get(address).data == content
