"""Exercise the extension's isolated readers in a disposable Chromium context."""

from __future__ import annotations

import pytest

from android_ui_analyser.platforms.web_extension_document import (
    document_identity,
    received_click,
    register_extension_readers,
    watch_click,
)

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def context():
    with sync_api.sync_playwright() as driver:
        register_extension_readers(driver)
        try:
            browser = driver.chromium.launch()
        except sync_api.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Playwright Chromium unavailable")
            raise
        try:
            context = browser.new_context()
            context.route("**/*", lambda route: route.fulfill(
                content_type="text/html",
                body="""<!doctype html>
                <button style="width:160px;height:60px">Open</button>
                <button style="width:160px;height:60px">Other</button>
                <script>
                Object.defineProperty(window, 'navigation', {
                    value:{currentEntry:{id:'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'}}});
                Object.defineProperty(performance,'timeOrigin',{value:1});
                window.dispatchEvent = () => false;
                window.changes = 0;
                const observer = new MutationObserver(list => changes += list.length);
                addEventListener('load', () => observer.observe(document, {
                    attributes:true, subtree:true, childList:true
                }));
                </script>""",
            ))
            yield context
        finally:
            browser.close()


def test_same_address_and_page_scripts_cannot_substitute_document_identity(context):
    with context.new_page() as page, context.new_page() as other:
        assert document_identity(page) is None
        for tab in [page, other]:
            tab.goto("https://example.test/entry")
        original = document_identity(page)
        assert original and original != "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa_1"
        assert original == document_identity(page)
        assert original != document_identity(other)
        assert page.evaluate("window.changes") == 0
        page.reload()
        assert original != document_identity(page)


def test_history_edits_keep_the_same_document_proof_until_replaced(context):
    with context.new_page() as page, context.new_page() as other:
        page.goto("https://example.test/entry")
        original = document_identity(page)
        assert original
        # A modal writes state without changing the address. A tab switches
        # routes and then amends its entry. Neither creates a new document.
        for edit in [
            "history.replaceState({open:true}, '', location.href)",
            "history.pushState({}, '', '/section')",
            "history.replaceState({}, '', '/section#tab')",
        ]:
            page.evaluate(edit)
            assert document_identity(page) == original
        other.goto(page.url)
        assert document_identity(other) != original
        assert page.evaluate("window.changes") == 0
        page.reload()
        assert document_identity(page) != original


@pytest.mark.parametrize("input_kind", ["trusted", "synthetic", "other", "different-point", "none"])
def test_only_the_intended_trusted_click_can_acknowledge_once(context, input_kind):
    with context.new_page() as page:
        page.goto("https://example.test/form")
        button, other = page.query_selector_all("button")
        position = {"x": 22.0, "y": 17.0}
        nonce = watch_click(button, position, 1500)
        assert nonce is not None
        if input_kind == "trusted":
            button.click(position=position)
        elif input_kind == "synthetic":
            button.evaluate("element => element.click()")
        elif input_kind == "other":
            other.click(position=position)
        elif input_kind == "different-point":
            button.click(position={"x": 100, "y": 17})
        assert received_click(page, nonce) is (input_kind == "trusted")
        assert not received_click(page, nonce)
        assert page.evaluate("window.changes") == 0
