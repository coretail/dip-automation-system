"""Run from repo root with Playwright and Chromium. All HTTP requests are intercepted."""
from pathlib import Path
from shutil import which

from jinja2 import Environment, ChoiceLoader, DictLoader, FileSystemLoader
from playwright.sync_api import sync_playwright

env = Environment(loader=ChoiceLoader([
    DictLoader({"base.html": "<!doctype html>{% block content %}{% endblock %}"}),
    FileSystemLoader("app/templates"),
]))
env.filters["decode_flash"] = lambda value: value
html = env.get_template("edit_product.html").render(
    lampiran_groups={}, efek_samping=dict(current_year=2026, current_half=2),
    product=dict(id="demo", nama_produk="Demo", perusahaan="PT Heka"),
    request={"cookies": {}},
)

url = "https://local.invalid/products/demo/edit"
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=which("chromium"))
    page = browser.new_page()
    page.set_default_timeout(5000)
    posts = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def handle(route):
        request = route.request
        if request.url == url and request.method == "POST":
            posts.append(route)
        elif request.url == url:
            route.fulfill(content_type="text/html; charset=utf-8", body=html)
        elif request.url in ("https://local.invalid/static/lampiran.js", "https://local.invalid/static/efek_samping.js"):
            route.fulfill(path=Path("app") / request.url.split("invalid/")[1])
        else:
            route.abort()

    page.route("**/*", handle)
    page.goto(url)
    # Accelerate only the manual recovery timer.
    page.evaluate("""() => {
        const later = window.setTimeout;
        window.setTimeout = (fn, ms, ...args) => later(fn, ms === 15000 ? 100 : ms, ...args);
    }""")
    save = page.locator("#save-product")
    name = page.locator('[name="nama_produk"]')
    form = page.locator("#edit-product-form")
    label = save.inner_text()
    name.fill("")
    save.click()
    assert save.is_enabled() and not posts
    name.fill("Demo")
    page.evaluate("""() => {
        document.querySelector('#formula-rows-container').innerHTML =
          '<input name="raw_material_id" value="demo"><input name="percentage" value="50">';
    }""")
    save.click()
    assert save.is_enabled() and not posts
    page.locator('[name="percentage"]').fill("100")
    page.evaluate("""() => {
        const input = document.querySelector('#edit-product-form input[type=file][accept=".pdf"]');
        const transfer = new DataTransfer();
        transfer.items.add(new File([new Uint8Array(10 * 1024 * 1024 + 1)], 'large.pdf'));
        input.files = transfer.files;
    }""")
    save.click()
    assert save.is_enabled() and not posts
    page.evaluate("""() => {
        document.addEventListener('submit', e => e.preventDefault(), {once:true});
    }""")
    save.click()
    page.wait_for_selector("#save-product:enabled")
    assert not posts
    page.evaluate("""() => {
        const form = document.querySelector('#edit-product-form');
        const save = document.querySelector('#save-product');
        save.click();
        save.click();
        form.requestSubmit();
        if (!save.disabled || form.ariaBusy !== "true" || save.textContent !== "Sedang menyimpan…") {
            throw Error("Save lock missing");
        }
    }""")
    page.wait_for_timeout(150)
    assert len(posts) == 1
    posts[0].abort("aborted")
    page.wait_for_timeout(250)
    if save.is_disabled():
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator("#unlock-product-save").click()
    for field in ("nama_produk", "formula_submitted", "raw_material_id", "percentage"):
        assert f'name="{field}"'.encode() in posts[0].request.post_data_buffer
    page.wait_for_selector("#save-product:enabled")
    name.focus()
    page.keyboard.press("Enter")
    page.keyboard.press("Enter")
    page.wait_for_timeout(150)
    assert len(posts) == 2
    posts[-1].fulfill(content_type="text/html; charset=utf-8", body="<p>Saved</p>")
    page.wait_for_selector("p:text('Saved')")
    page.go_back()
    assert save.is_enabled() and save.inner_text() == label and not form.get_attribute("aria-busy")
    assert not errors, errors
    browser.close()
    print("PASS")
