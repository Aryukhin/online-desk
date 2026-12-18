import asyncio
import io
import json
import os
import re
import tempfile
import threading
import uuid
from base64 import b64decode, b64encode
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from desk.asgi import Disconnected, LiveBoard
from tests.asgi_server import serve
from tests.test_desk import PASSWORD


def canvas_point(page, x, y):
    box = page.locator("#canvas").bounding_box()
    return box["x"] + x, box["y"] + y


def draw(page, start, end, release=True):
    page.mouse.move(*canvas_point(page, *start))
    page.mouse.down()
    page.mouse.move(*canvas_point(page, *end), steps=8)
    if release:
        page.mouse.up()


def draw_with_stylus(cdp, page, start, end):
    for event, pos, button, buttons in (
        ("mousePressed", start, "left", 1),
        ("mouseMoved", end, "none", 1),
        ("mouseReleased", end, "left", 0),
    ):
        x, y = canvas_point(page, *pos)
        cdp.send("Input.dispatchMouseEvent", {
            "type": event, "x": x, "y": y, "button": button, "buttons": buttons,
            "clickCount": 1, "pointerType": "pen",
        })


def touch(cdp, page, event, *points):
    coordinates = [
        {"x": x, "y": y, "id": index}
        for index, (x, y) in enumerate(canvas_point(page, *pos) for pos in points)
    ]
    cdp.send("Input.dispatchTouchEvent", {"type": event, "touchPoints": coordinates})


def drag_with_touch(cdp, page, start, end):
    touch(cdp, page, "touchStart", start)
    touch(cdp, page, "touchMove", end)
    touch(cdp, page, "touchEnd")


def pixel(page, point, hex_color, present=True):
    rgb = [int(hex_color[i:i + 2], 16) for i in (1, 3, 5)]
    page.wait_for_function(
        """([x,y,rgb,present]) => {
            const canvas = document.getElementById("canvas");
            if (!canvas.clientWidth || !canvas.width) return false;
            const scale = canvas.width / canvas.clientWidth;
            const match = [canvas, document.getElementById("canvas-overlay")].some((layer) => {
                const data = layer.getContext("2d").getImageData(Math.round(x*scale), Math.round(y*scale), 1, 1).data;
                return data[3] > 170 && rgb.every((part,i) => Math.abs(part - data[i]) < 12);
            });
            return match === present;
        }""",
        arg=[*point, rgb, present],
        timeout=7000,
    )


def saved(page):
    expect(page.locator("#status")).to_be_visible(timeout=7000)
    expect(page.locator("#status")).to_have_text("Сохранено", timeout=7000)


def state(page, board):
    return page.evaluate(
        """async (id) => {
            const headers = {"X-Desk-Client": sessionStorage.getItem("desk-client")};
            if (location.pathname.startsWith("/join/")) headers.Authorization = "Bearer " + location.hash.slice(1);
            return await (await fetch("/api/boards/" + id + "/sync", {headers})).json();
        }""",
        board,
    )


def verify(page, board, condition):
    # Realtime updates and the offline queue converge asynchronously.
    for _ in range(60):
        if condition(state(page, board)):
            return
        page.wait_for_timeout(100)
    raise AssertionError(state(page, board))


def queued_ops(page, board, count):
    page.wait_for_function(
        """async ([board, expected]) => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("queue").objectStore("queue").getAll();
                r.onsuccess = () => {
                    db.close();
                    resolve(r.result.filter((item) => item.board.startsWith(board + ":")).length === expected);
                };
            });
        }""",
        arg=[board, count],
        timeout=7000,
    )
    return page.evaluate(
        """async (board) => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("queue").objectStore("queue").getAll();
                r.onsuccess = () => {
                    db.close();
                    resolve(r.result.filter((item) => item.board.startsWith(board + ":")).map((item) => item.op));
                };
            });
        }""",
        board,
    )


def check_offline_undo_redo_follow_up(browser, url):
    teacher_context = browser.new_context(viewport={"width": 1200, "height": 780})
    guest_context = browser.new_context(viewport={"width": 1100, "height": 760})
    teacher = teacher_context.new_page()
    guest = guest_context.new_page()
    errors = []
    teacher.on("pageerror", lambda error: errors.append(str(error)))
    guest.on("pageerror", lambda error: errors.append(str(error)))

    def open_temp_board(title):
        teacher.goto(url + "/teacher?section=boards")
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название", exact=True).fill(title)
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        saved(teacher)
        board = urlparse(teacher.url).path.split("/")[-1]
        invite = state(teacher, board)["invite"]
        guest.goto(url + "/join/" + board + "#" + invite)
        saved(guest)
        return board

    teacher.goto(url + "/teacher")
    teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
    teacher.get_by_role("button", name="Войти").click()
    teacher.get_by_role("link", name="Мои доски").click()
    expect(teacher.get_by_role("button", name="Новая доска")).to_be_visible(timeout=7000)

    # Scenario 1: offline create, move, undo, then another move.
    undo_board = open_temp_board("Офлайн-отмена")
    teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text("Нет связи")
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    draw(teacher, (360, 220), (480, 220))
    pixel(teacher, (420, 220), "#275fe5")
    teacher.get_by_role("button", name="Выбор", exact=True).click()
    draw(teacher, (420, 220), (420, 320))
    pixel(teacher, (420, 320), "#275fe5")
    teacher.get_by_role("button", name="Отмена", exact=True).click()
    pixel(teacher, (420, 220), "#275fe5")
    pixel(teacher, (420, 320), "#275fe5", present=False)
    draw(teacher, (420, 220), (560, 220))
    pixel(teacher, (560, 220), "#275fe5")

    ops = queued_ops(teacher, undo_board, 4)
    assert [op["kind"] for op in ops] == ["put", "put", "undo", "put"], ops
    assert ops[0]["expected"] is None
    assert ops[1]["expected"] == ops[0]["id"]
    assert ops[3]["expected"] == ops[2]["id"]
    expected_obj = ops[0]["object"]
    expected_val = ops[3]["value"]

    teacher_context.set_offline(False)
    saved(teacher)
    verify(guest, undo_board, lambda data: len(data["objects"]) == 1
           and data["objects"][0]["id"] == expected_obj
           and data["objects"][0]["value"] == expected_val)
    pixel(guest, (560, 220), "#275fe5")
    teacher.reload()
    saved(teacher)
    assert state(teacher, undo_board)["objects"][0]["value"] == expected_val
    pixel(teacher, (560, 220), "#275fe5")

    # Scenario 2: offline redo followed by a batch edit.
    redo_board = open_temp_board("Офлайн-повтор")
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    draw(teacher, (360, 200), (460, 200))
    draw(teacher, (360, 260), (460, 260))
    saved(teacher)
    teacher.get_by_role("button", name="Выбор", exact=True).click()
    draw(teacher, (320, 170), (500, 300))
    draw(teacher, (410, 200), (410, 320))
    saved(teacher)
    teacher.get_by_role("button", name="Отмена", exact=True).click()
    saved(teacher)
    pixel(teacher, (410, 200), "#275fe5")
    pixel(teacher, (410, 260), "#275fe5")

    teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text("Нет связи")
    teacher.locator("#redo").click()
    pixel(teacher, (410, 320), "#275fe5")
    pixel(teacher, (410, 380), "#275fe5")
    draw(teacher, (320, 290), (500, 420))
    teacher.get_by_role("button", name="Красный", exact=True).click()
    pixel(teacher, (410, 320), "#c53947")
    pixel(teacher, (410, 380), "#c53947")

    redo_ops = queued_ops(teacher, redo_board, 2)
    assert [op["kind"] for op in redo_ops] == ["redo", "batch"], redo_ops
    assert len(redo_ops[1]["ops"]) == 2
    assert all(sub["expected"] == redo_ops[0]["id"] for sub in redo_ops[1]["ops"])
    expected_batch = {sub["object"]: sub["value"] for sub in redo_ops[1]["ops"]}

    teacher_context.set_offline(False)
    saved(teacher)
    verify(guest, redo_board, lambda data: {item["id"]: item["value"] for item in data["objects"]} == expected_batch)
    pixel(guest, (410, 320), "#c53947")
    pixel(guest, (410, 380), "#c53947")
    teacher.reload()
    saved(teacher)
    assert {item["id"]: item["value"] for item in state(teacher, redo_board)["objects"]} == expected_batch
    pixel(teacher, (410, 320), "#c53947")
    pixel(teacher, (410, 380), "#c53947")

    assert not errors, errors
    teacher_context.close()
    guest_context.close()


def check_pdf_import_and_exports(browser, url):
    def hex_to_rgb(hex_color):
        return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))

    def rgb_close(a, b, tol=28):
        return all(abs(x - y) <= tol for x, y in zip(a, b))

    def count_color_pixels(img, hex_color, tol=24):
        target = hex_to_rgb(hex_color)
        rgb = img.convert("RGB")
        # Stride by 2 for fast deterministic scanning across large PNGs.
        w, h = rgb.size
        pix = rgb.load()
        hits = 0
        for y in range(0, h, 2):
            for x in range(0, w, 2):
                r, g, b = pix[x, y]
                if abs(r - target[0]) <= tol and abs(g - target[1]) <= tol and abs(b - target[2]) <= tol:
                    hits += 1
        return hits

    teacher_context = browser.new_context(viewport={"width": 1200, "height": 780}, accept_downloads=True)
    guest_context = browser.new_context(viewport={"width": 1100, "height": 760})
    teacher = teacher_context.new_page()
    guest = guest_context.new_page()
    errors = []
    teacher.on("pageerror", lambda error: errors.append(str(error)))
    guest.on("pageerror", lambda error: errors.append(str(error)))

    def open_board(title):
        teacher.goto(url + "/teacher?section=boards")
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название", exact=True).fill(title)
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        saved(teacher)
        board = urlparse(teacher.url).path.split("/")[-1]
        invite = state(teacher, board)["invite"]
        guest.goto(url + "/join/" + board + "#" + invite)
        saved(guest)
        return board

    teacher.goto(url + "/teacher")
    teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
    teacher.get_by_role("button", name="Войти").click()
    teacher.get_by_role("link", name="Мои доски").click()
    expect(teacher.get_by_role("button", name="Новая доска")).to_be_visible(timeout=7000)

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        # Build a temporary 5-page PDF with visually distinct A4-ratio pages.
        page_colors = ["#e03030", "#20a040", "#2860e0", "#e68a1e", "#8a38c8"]
        pdf_pages = [Image.new("RGB", (420, 594), hex_to_rgb(c)) for c in page_colors]
        pdf_path = tmp / "sample-5-pages.pdf"
        pdf_pages[0].save(pdf_path, "PDF", save_all=True, append_images=pdf_pages[1:])

        # 1. PDF import: validation, cancel, 1,3-5 range with pinning, sync, reload, undo/redo.
        import_board = open_board("Импорт PDF")
        teacher.get_by_role("button", name="Импорт PDF", exact=True).click()
        expect(teacher.locator("#pdf-import-dialog")).to_be_visible()
        teacher.locator("#pdf-import-file").set_input_files(str(pdf_path))
        expect(teacher.locator("#pdf-import-meta")).to_contain_text("страниц: 5", timeout=10000)

        # Invalid range leaves board unchanged.
        teacher.locator("#pdf-import-pages").fill("1-9")
        teacher.locator("#pdf-import-submit").click()
        expect(teacher.locator("#pdf-import-error")).to_be_visible()
        expect(teacher.locator("#pdf-import-dialog")).to_be_visible()
        assert state(teacher, import_board)["objects"] == []

        # Cancellation leaves board unchanged.
        teacher.locator("#pdf-import-cancel").click()
        expect(teacher.locator("#pdf-import-dialog")).to_be_hidden()
        assert state(teacher, import_board)["objects"] == []

        # Import pages 1,3-5 pinned onto the board.
        teacher.get_by_role("button", name="Импорт PDF", exact=True).click()
        teacher.locator("#pdf-import-file").set_input_files(str(pdf_path))
        expect(teacher.locator("#pdf-import-meta")).to_contain_text("страниц: 5", timeout=10000)
        teacher.locator("#pdf-import-pages").fill("1,3-5")
        teacher.locator("#pdf-import-pin").check()
        teacher.locator("#pdf-import-submit").click()
        expect(teacher.locator("#pdf-import-dialog")).to_be_hidden(timeout=15000)
        saved(teacher)

        verify(guest, import_board, lambda data: len(data["objects"]) == 4)
        teacher_objs = state(teacher, import_board)["objects"]
        guest_objs = state(guest, import_board)["objects"]
        assert [o["id"] for o in teacher_objs] == [o["id"] for o in guest_objs]
        assert len({o["value"]["asset"] for o in teacher_objs}) == 4

        expected_colors = [page_colors[0], page_colors[2], page_colors[3], page_colors[4]]
        for idx, obj in enumerate(teacher_objs):
            val = obj["value"]
            assert val["type"] == "image" and val.get("pinned") is True, val
            assert abs(val["w"] / val["h"] - 420 / 594) < 0.03, val
            if idx > 0:
                prev = teacher_objs[idx - 1]["value"]
                assert val["y"] >= prev["y"] + prev["h"] + 20, (prev, val)
            asset_b64 = teacher.evaluate(
                """async ([board, asset]) => {
                    const res = await fetch(`/api/boards/${board}/assets/${asset}`, {
                        headers: {"X-Desk-Client": sessionStorage.getItem("desk-client")},
                    });
                    if (!res.ok) throw new Error("asset " + res.status);
                    const buf = new Uint8Array(await res.arrayBuffer());
                    let bin = "";
                    for (const b of buf) bin += String.fromCharCode(b);
                    return btoa(bin);
                }""",
                [import_board, val["asset"]],
            )
            img = Image.open(io.BytesIO(b64decode(asset_b64))).convert("RGB")
            center = img.getpixel((img.width // 2, img.height // 2))
            assert rgb_close(center, hex_to_rgb(expected_colors[idx])), (idx, center, expected_colors[idx])

        # Reload both clients and verify imported pages survive and render.
        teacher.reload()
        guest.reload()
        saved(teacher)
        saved(guest)
        reloaded = state(teacher, import_board)["objects"]
        assert [o["id"] for o in reloaded] == [o["id"] for o in teacher_objs]
        assert [o["value"]["asset"] for o in reloaded] == [o["value"]["asset"] for o in teacher_objs]
        assert all(o["value"].get("pinned") is True for o in reloaded)
        first = reloaded[0]["value"]
        pixel(teacher, (first["x"] + first["w"] / 2, first["y"] + first["h"] / 2), expected_colors[0])

        # Single undo removes all 4 imported pages; redo restores all 4.
        teacher.get_by_role("button", name="Отмена", exact=True).click()
        saved(teacher)
        verify(guest, import_board, lambda data: data["objects"] == [])
        teacher.get_by_role("button", name="Повтор", exact=True).click()
        saved(teacher)
        verify(guest, import_board, lambda data: len(data["objects"]) == 4)

        # 2. Selected-area export (PNG & intercepted print), empty disabled, stale rejection.
        export_board = open_board("Экспорт области")
        teacher.locator("#export-btn").click()
        expect(teacher.locator("#export-scope-all")).to_be_checked()
        expect(teacher.locator("#export-scope-selection")).to_be_disabled()
        teacher.locator("#export-close").click()

        teacher.get_by_role("button", name="Перо", exact=True).click()
        teacher.get_by_label("Толщина пера").select_option("14")
        teacher.get_by_role("button", name="Красный", exact=True).click()
        draw(teacher, (320, 220), (460, 220))
        saved(teacher)
        teacher.get_by_role("button", name="Синий", exact=True).click()
        draw(teacher, (680, 440), (820, 440))
        saved(teacher)
        verify(guest, export_board, lambda data: len(data["objects"]) == 2)

        # Select ONLY the red stroke.
        teacher.get_by_role("button", name="Выбор", exact=True).click()
        teacher.mouse.click(*canvas_point(teacher, 390, 220))
        expect(teacher.locator("#erase")).to_be_enabled()

        teacher.locator("#export-btn").click()
        expect(teacher.locator("#export-scope-selection")).to_be_enabled()
        teacher.locator("#export-scope-selection").check()
        with teacher.expect_download() as sel_dl:
            teacher.locator("#export-png").click()
        sel_png_path = tmp / "selected.png"
        sel_dl.value.save_as(sel_png_path)
        sel_img = Image.open(sel_png_path).convert("RGB")
        assert count_color_pixels(sel_img, "#c53947") > 40, "selected PNG missing red stroke"
        assert count_color_pixels(sel_img, "#275fe5") == 0, "selected PNG leaked blue stroke or handles"

        # Intercept window.print and compare printed sheet pixels with selected PNG.
        teacher.evaluate("""() => {
            window.__printCount = 0;
            window.__printDataUrl = null;
            window.print = () => {
                window.__printCount += 1;
                const img = document.getElementById("print-sheet");
                const c = document.createElement("canvas");
                c.width = img.naturalWidth;
                c.height = img.naturalHeight;
                c.getContext("2d").drawImage(img, 0, 0);
                window.__printDataUrl = c.toDataURL("image/png");
            };
        }""")
        teacher.locator("#export-btn").click()
        teacher.locator("#export-scope-selection").check()
        teacher.locator("#export-pdf").click()
        teacher.wait_for_function("() => window.__printCount === 1", timeout=7000)
        print_data_url = teacher.evaluate("() => window.__printDataUrl")
        print_img = Image.open(io.BytesIO(b64decode(print_data_url.split(",", 1)[1]))).convert("RGB")
        assert print_img.size == sel_img.size, (print_img.size, sel_img.size)
        assert print_img.tobytes() == sel_img.tobytes(), "selected print pixels differ from PNG"

        # Full-board export still includes both strokes and is larger than selected area.
        teacher.locator("#export-btn").click()
        expect(teacher.locator("#export-scope-all")).to_be_checked()
        with teacher.expect_download() as full_dl:
            teacher.locator("#export-png").click()
        full_png_path = tmp / "full.png"
        full_dl.value.save_as(full_png_path)
        full_img = Image.open(full_png_path).convert("RGB")
        assert count_color_pixels(full_img, "#c53947") > 40
        assert count_color_pixels(full_img, "#275fe5") > 40
        assert full_img.width > sel_img.width and full_img.height > sel_img.height

        # Stale selection: guest deletes the selected red stroke while dialog is open on selection scope.
        red_obj = next(o for o in state(teacher, export_board)["objects"] if o["value"]["color"] == "#c53947")
        teacher.locator("#export-btn").click()
        teacher.locator("#export-scope-selection").check()
        guest.evaluate(
            """async ([board, objId, rev, opId]) => {
                const res = await fetch(`/api/boards/${board}/operation`, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "X-Desk-Client": sessionStorage.getItem("desk-client"),
                        "Authorization": "Bearer " + location.hash.slice(1),
                    },
                    body: JSON.stringify({ id: opId, kind: "delete", object: objId, expected: rev }),
                });
                if (!res.ok) throw new Error("delete " + res.status);
            }""",
            [export_board, red_obj["id"], red_obj["revision"], str(uuid.uuid4())],
        )
        verify(teacher, export_board, lambda data: len(data["objects"]) == 1)
        teacher.locator("#export-png").click()
        expect(teacher.locator("#export-error")).to_be_visible()
        expect(teacher.locator("#export-dialog")).to_be_visible()
        teacher.locator("#export-close").click()

        # 3. Multi-page A4 notes PDF export spanning 2x2 pages in reading order.
        notes_board = open_board("Конспект урока")
        notes_strokes = [
            ("#c53947", [[100, 100], [420, 100]]),     # Page 1: top-left (red)
            ("#14795c", [[1300, 100], [1620, 100]]),   # Page 2: top-right (green)
            ("#d97706", [[100, 1900], [420, 1900]]),   # Page 3: bottom-left (orange)
            ("#275fe5", [[1300, 1900], [1620, 1900]]), # Page 4: bottom-right (blue)
        ]
        teacher.evaluate(
            """async ([board, opId, ops]) => {
                const res = await fetch(`/api/boards/${board}/operation`, {
                    method: "POST",
                    headers: {
                        "Content-Type": "application/json",
                        "X-Desk-Client": sessionStorage.getItem("desk-client"),
                    },
                    body: JSON.stringify({ id: opId, kind: "batch", ops }),
                });
                if (!res.ok) throw new Error("batch " + res.status);
            }""",
            [
                notes_board,
                str(uuid.uuid4()),
                [
                    {
                        "kind": "put",
                        "object": str(uuid.uuid4()),
                        "expected": None,
                        "value": {"type": "stroke", "points": pts, "color": color, "width": 24},
                    }
                    for color, pts in notes_strokes
                ],
            ],
        )
        verify(teacher, notes_board, lambda data: len(data["objects"]) == 4)
        teacher.evaluate("() => { window.__printCount = 0; window.print = () => { window.__printCount += 1; }; }")

        teacher.locator("#export-btn").click()
        with teacher.expect_download() as notes_dl:
            teacher.locator("#export-notes-pdf").click()
        expect(teacher.locator("#export-dialog")).to_be_hidden(timeout=10000)
        assert teacher.evaluate("() => window.__printCount") == 0
        assert notes_dl.value.suggested_filename.endswith(".pdf")
        notes_pdf_path = tmp / "notes.pdf"
        notes_dl.value.save_as(notes_pdf_path)
        pdf_bytes = notes_pdf_path.read_bytes()
        assert pdf_bytes.startswith(b"%PDF-1.4")

        # Reopen downloaded multi-page PDF with vendored PDF.js and verify A4 dimensions & page content order.
        inspected = teacher.evaluate(
            """async (pdfB64) => {
                const { loadPdfJs, openPdfDocument, renderPdfPage } = await import("/pdf-preview.js");
                const bin = atob(pdfB64);
                const data = new Uint8Array(bin.length);
                for (let i = 0; i < bin.length; i++) data[i] = bin.charCodeAt(i);
                const pdfjs = await loadPdfJs();
                const task = openPdfDocument(pdfjs, { data });
                const pdf = await task.promise;
                const pages = [];
                const canvas = document.createElement("canvas");
                try {
                    for (let n = 1; n <= pdf.numPages; n++) {
                        const page = await pdf.getPage(n);
                        const base = page.getViewport({ scale: 1 });
                        await renderPdfPage(pdfjs, page, canvas, { maxSide: 900, scale: 1 });
                        pages.push({
                            width: base.width,
                            height: base.height,
                            png: canvas.toDataURL("image/png"),
                        });
                    }
                } finally {
                    canvas.width = canvas.height = 0;
                    await task.destroy();
                }
                return { numPages: pdf.numPages, pages };
            }""",
            b64encode(pdf_bytes).decode(),
        )
        assert inspected["numPages"] == 4, inspected["numPages"]
        for page_info in inspected["pages"]:
            assert abs(page_info["width"] - 595.28) < 1.0, page_info
            assert abs(page_info["height"] - 841.89) < 1.0, page_info
        rendered_pages = [
            Image.open(io.BytesIO(b64decode(p["png"].split(",", 1)[1]))).convert("RGB")
            for p in inspected["pages"]
        ]
        assert count_color_pixels(rendered_pages[0], "#c53947") > 20
        assert count_color_pixels(rendered_pages[0], "#275fe5") == 0
        assert count_color_pixels(rendered_pages[1], "#14795c") > 20
        assert count_color_pixels(rendered_pages[2], "#d97706") > 20
        assert count_color_pixels(rendered_pages[3], "#275fe5") > 20
        assert count_color_pixels(rendered_pages[3], "#c53947") == 0

    assert not errors, errors
    teacher_context.close()
    guest_context.close()


def check_navigation_gestures(browser, url):
    context = browser.new_context(viewport={"width": 1200, "height": 780}, has_touch=True)
    page = context.new_page()
    cdp = context.new_cdp_session(page)
    sockets = []
    page.on("websocket", lambda socket: sockets.append(socket))
    page.goto(url + "/teacher")
    page.get_by_label("Пароль преподавателя").fill(PASSWORD)
    page.get_by_role("button", name="Войти").click()
    page.get_by_role("link", name="Мои доски").click()
    page.get_by_role("button", name="Новая доска").click()
    page.get_by_label("Название", exact=True).fill("Жесты")
    page.get_by_role("button", name="Сохранить", exact=True).click()
    saved(page)
    gestures = page.get_by_role("button", name="Жесты", exact=True)
    expect(gestures).to_have_attribute("aria-pressed", "false")
    expect(page.get_by_role("button", name="Перо", exact=True)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#minimap")).to_be_hidden()
    board = urlparse(page.url).path.split("/")[-1]

    png = page.evaluate("""() => {
        const image = document.createElement("canvas");
        image.width = 140;
        image.height = 100;
        const ctx = image.getContext("2d");
        ctx.fillStyle = "#e89f26";
        ctx.fillRect(0, 0, image.width, image.height);
        return image.toDataURL().split(",")[1];
    }""")
    upload = {"name": "picture.png", "mimeType": "image/png", "buffer": b64decode(png)}
    upload_url = f"**/api/boards/{board}/assets"
    page.route(upload_url, lambda route: route.fulfill(
        status=502, content_type="text/html", body="<h1>Bad Gateway</h1>",
    ), times=1)
    page.locator("#image-file").set_input_files(upload)
    verify(page, board, lambda data: len(data["objects"]) == 1)
    image = state(page, board)["objects"][0]["value"]
    assert image["type"] == "image"
    x, y = image["x"], image["y"]

    def image_is(data, position):
        pictures = [obj["value"] for obj in data["objects"] if obj["value"]["type"] == "image"]
        return len(pictures) == 1 and (pictures[0]["x"], pictures[0]["y"]) == position

    gestures.click()
    draw(page, (x + 25, y + 25), (x + 95, y + 60))
    x, y = x + 70, y + 35
    verify(page, board, lambda data: image_is(data, (x, y)))
    draw(page, (450, 180), (500, 210))
    pixel(page, (x + image["w"] + 20, y + 45), "#e89f26")
    assert len(state(page, board)["objects"]) == 1

    gestures.click()
    page.get_by_role("button", name="Ластик", exact=True).click()
    draw_with_stylus(cdp, page, (330, 160), (350, 160))
    page.get_by_role("button", name="Перо", exact=True).click()
    expect(gestures).to_have_attribute("aria-pressed", "false")
    drag_with_touch(cdp, page, (x + 75, y + 55), (x - 5, y + 95))
    assert image_is(state(page, board), (x, y))
    pixel(page, (x + image["w"] + 20, y + 45), "#e89f26")
    page.wait_for_timeout(750)
    touch(cdp, page, "touchStart", (x + 75, y + 55))
    touch(cdp, page, "touchEnd")
    drag_with_touch(cdp, page, (x + 75, y + 55), (x - 5, y + 95))
    x, y = x - 80, y + 40
    verify(page, board, lambda data: image_is(data, (x, y)))
    drag_with_touch(cdp, page, (380, 180), (410, 160))
    pixel(page, (x + image["w"] + 65, y + 25), "#e89f26")
    assert len(state(page, board)["objects"]) == 1
    assert image_is(state(page, board), (x, y))

    # Drawing on the selected image must leave its position intact.
    page.get_by_role("button", name="Синий", exact=True).click()
    draw_with_stylus(cdp, page, (x + 110, y + 50), (x + 170, y + 50))
    pixel(page, (x + 140, y + 50), "#275fe5")
    verify(page, board, lambda data: len(data["objects"]) == 2 and image_is(data, (x, y)))

    page.get_by_role("button", name="Выбор", exact=True).click()
    draw_with_stylus(cdp, page, (480, 200), (550, 200))
    pixel(page, (510, 200), "#275fe5")
    verify(page, board, lambda data: len(data["objects"]) == 3 and image_is(data, (x, y)))

    page.get_by_role("button", name="Ластик", exact=True).click()
    draw_with_stylus(cdp, page, (x + 110, y + 50), (x + 170, y + 50))
    verify(page, board, lambda data: len(data["objects"]) == 2 and image_is(data, (x, y)))
    pixel(page, (x + 140, y + 50), "#e89f26")

    page.get_by_role("button", name="Линия", exact=True).click()
    draw(page, (620, 150), (720, 150))
    verify(page, board, lambda data: any(obj["value"]["type"] == "shape" for obj in data["objects"]))
    page.get_by_role("button", name="Выбор", exact=True).click()
    page.mouse.click(*canvas_point(page, 660, 150))
    draw(page, (720, 150), (740, 200))
    verify(page, board, lambda data: any(
        obj["value"]["type"] == "shape" and obj["value"]["x1"] == 540
        and obj["value"]["y1"] == 140 and obj["value"]["y2"] == 190 for obj in data["objects"]
    ))
    page.mouse.move(*canvas_point(page, x + 120, y + 60))
    page.mouse.wheel(0, -100)
    expect(page.locator("#zoom-reset")).not_to_have_text("100%")
    pixel(page, (x + 120, y + 60), "#e89f26")
    minimap = page.locator("#minimap")
    expect(minimap).to_be_visible()
    gestures.click()
    gestures.click()
    notice = page.locator("#board-notice").bounding_box()
    mini = minimap.bounding_box()
    assert notice["y"] + notice["height"] <= mini["y"]
    page.mouse.move(*canvas_point(page, x + 120, y + 60))
    page.mouse.wheel(0, 100)
    expect(page.locator("#zoom-reset")).to_have_text("100%")
    expect(minimap).to_be_hidden()

    original_send = LiveBoard.send_json

    async def delayed_ack(self, message):
        if message["type"] == "ack":
            await asyncio.sleep(0.65)
        return await original_send(self, message)

    remote_context = browser.new_context(viewport={"width": 1200, "height": 780})
    remote = remote_context.new_page()
    received = set()

    def track(socket):
        def on_frame(payload):
            frame = json.loads(payload)
            if frame["type"] == "state":
                received.update(event["id"] for event in frame["state"].get("events", []))
        socket.on("framereceived", on_frame)

    remote.on("websocket", track)
    initial = {entry["id"] for entry in state(page, board)["objects"]}
    invite = state(page, board)["invite"]
    remote.goto(url + "/join/" + board + "#" + invite)
    saved(remote)
    page.get_by_role("button", name="Перо", exact=True).click()
    with patch.object(LiveBoard, "send_json", delayed_ack):
        draw(remote, (780, 370), (865, 370), release=False)
        for row in (265, 290, 315, 340):
            draw_with_stylus(cdp, page, (350, row), (420, row))
        remote.mouse.up()
        expect(page.locator("#status")).to_have_text(re.compile("^Сохранение… · [1-9]"))
        for row in (265, 290, 315, 340):
            pixel(page, (390, row), "#275fe5")
        saved(page)
    verify(page, board, lambda data: len(data["objects"]) == 8)
    confirmed = state(remote, board)["objects"]
    ink = [entry for entry in confirmed if entry["id"] not in initial and entry["value"]["color"] == "#275fe5"]
    assert len(ink) == 4
    assert all(entry["revision"] in received for entry in ink)
    remote.get_by_role("button", name="Отмена", exact=True).click()
    verify(page, board, lambda data: len(data["objects"]) == 7)
    remote_context.close()

    page.get_by_role("button", name="Выбор", exact=True).click()
    page.wait_for_timeout(750)  # Ignore a palm contact immediately after lifting the stylus.
    drag_with_touch(cdp, page, (320, 247), (462, 351))
    expect(page.locator("#copy-selection")).to_be_enabled()
    page.locator("#copy-selection").tap()
    page.locator("#paste-selection").tap()
    page.touchscreen.tap(*canvas_point(page, 570, 430))
    saved(page)
    verify(page, board, lambda data: len(data["objects"]) >= 8)
    page.locator("#undo").tap()
    verify(page, board, lambda data: len(data["objects"]) == 7)

    # Add a second finger during an image gesture. Pinch must take over without moving the image.
    page.wait_for_timeout(750)
    first, second = (x + 105, y + 40), (x + 165, y + 40)
    touch(cdp, page, "touchStart", first)
    touch(cdp, page, "touchStart", first, second)
    touch(cdp, page, "touchMove", (first[0] - 25, first[1]), (second[0] + 25, second[1]))
    touch(cdp, page, "touchEnd")
    expect(page.locator("#zoom-reset")).not_to_have_text("100%")
    assert image_is(state(page, board), (x, y))

    # Safari may reject capture, then cancel a dot or lose capture mid-stroke.
    page.evaluate("""() => {
        const canvas = document.getElementById("canvas");
        const rect = canvas.getBoundingClientRect();
        const previousCapture = canvas.setPointerCapture;
        canvas.setPointerCapture = () => { throw new DOMException("Inactive pointer", "NotFoundError"); };
        const send = (type, pointerId, x, y) => canvas.dispatchEvent(new PointerEvent(type, {
            pointerId, pointerType: "pen", button: type === "pointermove" ? -1 : 0,
            buttons: type === "pointerup" ? 0 : 1, clientX: rect.left + x, clientY: rect.top + y,
        }));
        try {
            send("pointerdown", 51, 350, 375);
            send("pointermove", 51, 415, 375);
            send("pointerdown", 52, 350, 400);
            send("lostpointercapture", 52, 350, 400);
            send("pointermove", 52, 415, 400);
            send("pointerup", 52, 435, 400);
            send("pointerdown", 53, 350, 425);
            send("pointercancel", 53, 350, 425);
        } finally {
            canvas.setPointerCapture = previousCapture;
        }
    }""")
    def recovered(data):
        strokes = [item["value"]["points"] for item in data["objects"] if item["value"]["type"] == "stroke"]
        return len(data["objects"]) == 10 and [len(points) for points in strokes[-3:]] == [2, 3, 1]

    verify(page, board, recovered)
    page.reload()
    saved(page)
    verify(page, board, recovered)

    page.route(upload_url, lambda route: route.fulfill(
        status=403, content_type="text/html", body="<h1>Forbidden</h1>",
    ))
    page.locator("#image-file").set_input_files({**upload, "name": "denied.png"})
    expect(page.locator("#entrance-title")).to_have_text("Не удалось открыть доску")
    assert sockets[-1].is_closed()
    socket_count = len(sockets)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    page.wait_for_timeout(450)
    assert len(sockets) == socket_count
    context.close()


def draw_stylus_path(cdp, page, points, release=True):
    first = points[0]
    x, y = canvas_point(page, *first)
    cdp.send("Input.dispatchMouseEvent", {
        "type": "mousePressed", "x": x, "y": y, "button": "left", "buttons": 1,
        "clickCount": 1, "pointerType": "pen",
    })
    for pos in points[1:]:
        x, y = canvas_point(page, *pos)
        cdp.send("Input.dispatchMouseEvent", {
            "type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 1,
            "clickCount": 1, "pointerType": "pen",
        })
    if release:
        end = points[-1]
        x, y = canvas_point(page, *end)
        cdp.send("Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left", "buttons": 0,
            "clickCount": 1, "pointerType": "pen",
        })


def sample_layer_pixel(page, layer_id, point, hex_color, present=True):
    rgb = [int(hex_color[i:i + 2], 16) for i in (1, 3, 5)]
    matched = page.evaluate(
        """async ([layerId, x, y, rgb]) => {
            await new Promise((resolve) => requestAnimationFrame(() => resolve()));
            const layer = document.getElementById(layerId);
            const canvas = document.getElementById("canvas");
            if (!canvas.clientWidth || !layer.width) return false;
            const scale = layer.width / canvas.clientWidth;
            const data = layer.getContext("2d").getImageData(Math.round(x * scale), Math.round(y * scale), 1, 1).data;
            return data[3] > 170 && rgb.every((part, i) => Math.abs(part - data[i]) < 12);
        }""",
        [layer_id, *point, rgb],
    )
    assert matched is present, f"Expected {layer_id} pixel at {point} color {hex_color} present={present}, got {matched}"


def queued_entries(page, board):
    return page.evaluate(
        """async (board) => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("queue").objectStore("queue").getAll();
                r.onsuccess = () => {
                    db.close();
                    resolve(r.result.filter((item) => item.board.startsWith(board + ":")));
                };
            });
        }""",
        board,
    )


def check_stylus_sync_resilience(browser, url):
    teacher_context = browser.new_context(viewport={"width": 1200, "height": 780}, has_touch=True)
    guest_context = browser.new_context(viewport={"width": 1200, "height": 780})
    teacher = teacher_context.new_page()
    guest = guest_context.new_page()
    cdp = teacher_context.new_cdp_session(teacher)
    errors = []
    teacher.on("pageerror", lambda error: errors.append(str(error)))
    guest.on("pageerror", lambda error: errors.append(str(error)))

    teacher_sent, teacher_recv, guest_recv = [], [], []

    def track_teacher(socket):
        socket.on("framesent", lambda payload: teacher_sent.append(json.loads(payload)))
        socket.on("framereceived", lambda payload: teacher_recv.append(json.loads(payload)))

    def track_guest(socket):
        socket.on("framereceived", lambda payload: guest_recv.append(json.loads(payload)))

    teacher.on("websocket", track_teacher)
    guest.on("websocket", track_guest)

    def open_temp_board(title):
        teacher.goto(url + "/teacher?section=boards")
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название", exact=True).fill(title)
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        saved(teacher)
        board_id = urlparse(teacher.url).path.split("/")[-1]
        invite = state(teacher, board_id)["invite"]
        guest.goto(url + "/join/" + board_id + "#" + invite)
        saved(guest)
        return board_id

    teacher.goto(url + "/teacher")
    teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
    teacher.get_by_role("button", name="Войти").click()
    teacher.get_by_role("link", name="Мои доски").click()
    expect(teacher.get_by_role("button", name="Новая доска")).to_be_visible(timeout=7000)

    # Phase 1: Gated first ack, rapid pen words/fractions/dots, mid-stroke ack release + collaborator draw/move,
    # immediate overlay/scene pixel sampling, and preview persistence on the second client during backlog.
    board = open_temp_board("Синхронизация пера")
    guest.get_by_role("button", name="Перо", exact=True).click()
    guest.get_by_role("button", name="Красный", exact=True).click()
    guest.get_by_label("Толщина пера").select_option("8")
    draw(guest, (760, 220), (860, 220))
    saved(guest)
    pixel(teacher, (810, 220), "#c53947")
    mover_id = state(teacher, board)["objects"][0]["id"]

    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")
    teacher_sent.clear()
    teacher_recv.clear()
    guest_recv.clear()

    original_send = LiveBoard.send_json
    ack_held = threading.Event()
    gate_state = {"loop": None, "event": None, "gated": False}

    async def gated_first_ack(self, message):
        if message["type"] == "ack" and (self.actor or "").startswith("teacher:") and not gate_state["gated"]:
            gate_state["gated"] = True
            gate_state["loop"] = asyncio.get_running_loop()
            gate_state["event"] = asyncio.Event()
            ack_held.set()
            await gate_state["event"].wait()
        return await original_send(self, message)

    with patch.object(LiveBoard, "send_json", gated_first_ack):
        try:
            # Stroke 1: word-like polyline; gate holds its ack while state frames continue flowing.
            draw_stylus_path(cdp, teacher, [(300, 180), (360, 180), (360, 220)])
            assert ack_held.wait(5), "First teacher ack was not gated"
            sample_layer_pixel(teacher, "canvas", (330, 180), "#275fe5", present=True)
            sample_layer_pixel(teacher, "canvas-overlay", (330, 180), "#275fe5", present=False)

            # Stroke 2: fraction numerator drawn while first ack is still gated.
            draw_stylus_path(cdp, teacher, [(420, 175), (470, 175)])
            sample_layer_pixel(teacher, "canvas", (445, 175), "#275fe5", present=True)
            pixel(guest, (445, 175), "#275fe5")

            # Stroke 3: fraction bar drawn while first ack is still gated; Stroke 2 preview must remain visible on guest.
            draw_stylus_path(cdp, teacher, [(410, 200), (480, 200)])
            sample_layer_pixel(teacher, "canvas", (445, 200), "#275fe5", present=True)
            pixel(guest, (445, 200), "#275fe5")
            sample_layer_pixel(guest, "canvas-overlay", (445, 175), "#275fe5", present=True)
            sample_layer_pixel(guest, "canvas-overlay", (445, 200), "#275fe5", present=True)

            # Stroke 4: single-point punctuation dot while first ack is still gated.
            draw_stylus_path(cdp, teacher, [(505, 200)])
            sample_layer_pixel(teacher, "canvas", (505, 200), "#275fe5", present=True)
            pixel(guest, (505, 200), "#275fe5")
            sample_layer_pixel(guest, "canvas-overlay", (445, 175), "#275fe5", present=True)

            # Stroke 5: start stroke and hold pen down while guest draws + moves and earlier ack releases mid-stroke.
            draw_stylus_path(cdp, teacher, [(300, 260), (360, 260)], release=False)
            sample_layer_pixel(teacher, "canvas-overlay", (330, 260), "#275fe5", present=True)

            guest.get_by_role("button", name="Зелёный", exact=True).click()
            draw(guest, (760, 320), (860, 320))
            guest.get_by_role("button", name="Выбор", exact=True).click()
            draw(guest, (810, 220), (810, 270))
            saved(guest)
            pixel(teacher, (810, 270), "#c53947")
            pixel(teacher, (810, 320), "#14795c")

            # Release the gated first ack mid-stroke.
            acks_before_release = sum(1 for f in teacher_recv if f["type"] == "ack")
            assert acks_before_release == 0
            gate_state["loop"].call_soon_threadsafe(gate_state["event"].set)
            for _ in range(50):
                if any(f["type"] == "ack" for f in teacher_recv):
                    break
                teacher.wait_for_timeout(50)
            assert any(f["type"] == "ack" for f in teacher_recv), "Released ack never arrived mid-stroke"

            # Active stroke must still be intact on overlay after collaborator redraw and prior ack.
            sample_layer_pixel(teacher, "canvas-overlay", (330, 260), "#275fe5", present=True)
            for pt in ((330, 180), (445, 175), (445, 200), (505, 200)):
                sample_layer_pixel(teacher, "canvas", pt, "#275fe5", present=True)

            # Finish Stroke 5 and verify synchronous transfer from overlay to scene on the next frame.
            x_end, y_end = canvas_point(teacher, 430, 260)
            cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseMoved", "x": x_end, "y": y_end, "button": "none", "buttons": 1,
                "clickCount": 1, "pointerType": "pen",
            })
            cdp.send("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": x_end, "y": y_end, "button": "left", "buttons": 0,
                "clickCount": 1, "pointerType": "pen",
            })
            sample_layer_pixel(teacher, "canvas", (330, 260), "#275fe5", present=True)
            sample_layer_pixel(teacher, "canvas", (400, 260), "#275fe5", present=True)
            sample_layer_pixel(teacher, "canvas-overlay", (330, 260), "#275fe5", present=False)
        finally:
            if gate_state["loop"] and gate_state["event"]:
                gate_state["loop"].call_soon_threadsafe(gate_state["event"].set)

    saved(teacher)
    saved(guest)
    queued_ops(teacher, board, 0)

    # Prove overlap and non-destructive previews from recorded WebSocket frames.
    sent_ops = [f["data"] for f in teacher_sent if f["type"] == "operation"]
    assert len(sent_ops) == 5, sent_ops
    assert all(op["kind"] == "put" and op["expected"] is None for op in sent_ops)
    expected_ids = [op["object"] for op in sent_ops]
    assert len(set(expected_ids)) == 5
    first_ack_idx = next(i for i, f in enumerate(teacher_recv) if f["type"] == "ack")
    remote_state_before_ack = any(
        f["type"] == "state" and any(e["id"] not in {op["id"] for op in sent_ops} for e in f["state"].get("events", []))
        for f in teacher_recv[:first_ack_idx]
    )
    assert remote_state_before_ack, "Expected collaborator state frames before writer's first ack"

    # Stroke 2 preview must not be removed on guest before Stroke 2 commits.
    stroke2_id, stroke2_op_id = expected_ids[1], sent_ops[1]["id"]
    seen_stroke2_preview = False
    committed_stroke2 = False
    for frame in guest_recv:
        if frame["type"] != "state":
            continue
        if any(item["id"] == stroke2_id for item in frame["preview"]["replace"]):
            seen_stroke2_preview = True
        if any(ev["id"] == stroke2_op_id for ev in frame["state"].get("events", [])):
            committed_stroke2 = True
        if stroke2_id in frame["preview"]["remove"]:
            assert committed_stroke2, "Stroke 2 preview was removed before Stroke 2 committed"
    assert seen_stroke2_preview and committed_stroke2

    guest_committed_ids = [
        ev["id"] for frame in guest_recv if frame["type"] == "state"
        for ev in frame["state"].get("events", []) if ev["id"] in {op["id"] for op in sent_ops}
    ]
    assert len(guest_committed_ids) == 5 and len(set(guest_committed_ids)) == 5

    server_objects = state(teacher, board)["objects"]
    by_id = {item["id"]: item["value"] for item in server_objects}
    assert set(expected_ids) <= set(by_id)
    assert len(by_id[expected_ids[3]]["points"]) == 1  # single-point dot
    assert by_id[expected_ids[4]]["points"][-1][0] >= 420  # full path of mid-stroke release
    assert len(server_objects) == 7  # 5 blue teacher + 1 moved red guest + 1 green guest
    assert any(p[1] > 240 for p in by_id[mover_id]["points"])

    # Phase 2: Capture recovery, stale lostpointercapture with reused pointerId, pointercancel dot, coalesced events.
    teacher_sent.clear()
    teacher.evaluate("""() => {
        const canvas = document.getElementById("canvas");
        const rect = canvas.getBoundingClientRect();
        const send = (type, pointerId, x, y, extra = {}) => {
            const ev = new PointerEvent(type, {
                pointerId, pointerType: "pen", button: type === "pointermove" ? -1 : 0,
                buttons: type === "pointerup" ? 0 : 1, clientX: rect.left + x, clientY: rect.top + y, ...extra,
            });
            if (extra.coalesced) {
                ev.getCoalescedEvents = () => extra.coalesced.map(([cx, cy]) => new PointerEvent("pointermove", {
                    pointerId, pointerType: "pen", button: -1, buttons: 1,
                    clientX: rect.left + cx, clientY: rect.top + cy,
                }));
            }
            canvas.dispatchEvent(ev);
        };
        const prevCapture = canvas.setPointerCapture;
        const prevHas = canvas.hasPointerCapture;
        // Contact 1 & 2 reuse pointerId=77 with a stale lostpointercapture right after contact 2 captures.
        const captured = new Set();
        canvas.setPointerCapture = (id) => { captured.add(id); };
        canvas.hasPointerCapture = (id) => captured.has(id);
        try {
            send("pointerdown", 77, 300, 330);
            send("pointermove", 77, 350, 330, { coalesced: [[320, 330], [340, 330]] });
            send("pointerup", 77, 360, 330);
            captured.delete(77);
            send("pointerdown", 77, 300, 360);
            send("lostpointercapture", 77, 300, 360);  // stale: hasPointerCapture(77) is true
            send("pointermove", 77, 360, 360, { buttons: 0, pressure: 0 });
            send("pointerup", 77, 400, 360);
            captured.delete(77);
            // Contact 3: capture rejected + pointercancel dot.
            canvas.setPointerCapture = () => { throw new DOMException("Inactive", "NotFoundError"); };
            send("pointerdown", 78, 300, 390);
            send("pointercancel", 78, 300, 390);
        } finally {
            canvas.setPointerCapture = prevCapture;
            canvas.hasPointerCapture = prevHas;
        }
    }""")
    saved(teacher)
    phase2_ops = [f["data"] for f in teacher_sent if f["type"] == "operation"]
    assert len(phase2_ops) == 3, phase2_ops
    assert len(phase2_ops[0]["value"]["points"]) == 5  # down + 2 coalesced + move tail + up
    assert phase2_ops[1]["value"]["points"][-1][0] >= 395  # not truncated by stale lostpointercapture
    assert len(phase2_ops[2]["value"]["points"]) == 1  # cancelled single-point dot

    # Phase 3: Delayed IndexedDB enqueue, both ack/event orders, disconnect before ack + stale reply + reload parity.
    sync_board = open_temp_board("Очередь и переподключение")
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")
    guest.get_by_role("button", name="Перо", exact=True).click()
    guest.get_by_role("button", name="Зелёный", exact=True).click()
    guest.get_by_label("Толщина пера").select_option("8")

    # 3a: Delayed IndexedDB enqueue while drawing two consecutive strokes and receiving a collaborator stroke.
    teacher.evaluate("""() => {
        const desc = Object.getOwnPropertyDescriptor(IDBTransaction.prototype, "oncomplete");
        window.__origIdbOnComplete = desc;
        let remaining = 2;
        Object.defineProperty(IDBTransaction.prototype, "oncomplete", {
            configurable: true,
            get() { return desc.get.call(this); },
            set(fn) {
                if (remaining > 0 && this.mode === "readwrite" && this.objectStoreNames.contains("queue")
                    && !this.objectStoreNames.contains("boards")) {
                    remaining--;
                    return desc.set.call(this, (ev) => setTimeout(() => fn.call(this, ev), 220));
                }
                return desc.set.call(this, fn);
            },
        });
    }""")
    draw_stylus_path(cdp, teacher, [(300, 180), (390, 180)])
    draw_stylus_path(cdp, teacher, [(300, 220), (390, 220)])
    draw(guest, (720, 180), (810, 180))
    sample_layer_pixel(teacher, "canvas", (345, 180), "#275fe5", present=True)
    sample_layer_pixel(teacher, "canvas", (345, 220), "#275fe5", present=True)
    saved(teacher)
    saved(guest)
    teacher.evaluate("""() => {
        if (window.__origIdbOnComplete) Object.defineProperty(IDBTransaction.prototype, "oncomplete", window.__origIdbOnComplete);
    }""")
    verify(teacher, sync_board, lambda data: len(data["objects"]) == 3)

    # 3a2: Reload while the first IndexedDB completion callback is still delayed — both strokes must survive.
    teacher_context.set_offline(True)
    teacher.evaluate("""() => {
        const desc = Object.getOwnPropertyDescriptor(IDBTransaction.prototype, "oncomplete");
        window.__origIdbOnComplete2 = desc;
        let held = false;
        Object.defineProperty(IDBTransaction.prototype, "oncomplete", {
            configurable: true,
            get() { return desc.get.call(this); },
            set(fn) {
                if (!held && this.mode === "readwrite" && this.objectStoreNames.contains("queue")
                    && !this.objectStoreNames.contains("boards")) {
                    held = true;
                    return desc.set.call(this, (ev) => setTimeout(() => fn.call(this, ev), 5000));
                }
                return desc.set.call(this, fn);
            },
        });
    }""")
    draw_stylus_path(cdp, teacher, [(300, 140), (390, 140)])
    draw_stylus_path(cdp, teacher, [(300, 160), (390, 160)])
    sample_layer_pixel(teacher, "canvas", (345, 140), "#275fe5", present=True)
    sample_layer_pixel(teacher, "canvas", (345, 160), "#275fe5", present=True)
    # Give IndexedDB a brief moment to commit both already-submitted transactions before reloading,
    # well before the 5000ms delayed JS oncomplete callback for the first stroke would fire.
    teacher.wait_for_timeout(120)
    teacher.reload(wait_until="domcontentloaded")
    teacher_context.set_offline(False)
    expect(teacher.locator("#workspace")).to_be_visible(timeout=15000)
    saved(teacher)
    verify(teacher, sync_board, lambda data: len(data["objects"]) == 5)
    sample_layer_pixel(teacher, "canvas", (345, 140), "#275fe5", present=True)
    sample_layer_pixel(teacher, "canvas", (345, 160), "#275fe5", present=True)
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")

    # 3b: Both ack/event orders (state before ack, then ack before state).
    async def state_before_ack(self, message):
        if message["type"] == "ack" and (self.actor or "").startswith("teacher:"):
            await asyncio.sleep(0.18)
        return await original_send(self, message)

    teacher_recv.clear()
    with patch.object(LiveBoard, "send_json", state_before_ack):
        draw_stylus_path(cdp, teacher, [(300, 260), (390, 260)])
        saved(teacher)
    order_a = [f["type"] for f in teacher_recv if f["type"] == "ack" or (f["type"] == "state" and f["state"].get("events"))]
    assert order_a[:2] == ["state", "ack"], order_a

    async def ack_before_state(self, message):
        if message["type"] == "state" and (self.actor or "").startswith("teacher:") and message["state"].get("events"):
            await asyncio.sleep(0.18)
        return await original_send(self, message)

    teacher_recv.clear()
    with patch.object(LiveBoard, "send_json", ack_before_state):
        draw_stylus_path(cdp, teacher, [(300, 300), (390, 300)])
        saved(teacher)
        for _ in range(40):
            if any(f["type"] == "state" and f["state"].get("events") for f in teacher_recv):
                break
            teacher.wait_for_timeout(50)
    order_b = [f["type"] for f in teacher_recv if f["type"] == "ack" or (f["type"] == "state" and f["state"].get("events"))]
    assert order_b[:2] == ["ack", "state"], order_b

    # 3c: Disconnect before ack -> collaborator edits committed stroke -> teacher draws pending stroke offline,
    # reloads with durable queue, reconnects -> replay preserves actor/IDs, collaborator revision survives stale reply,
    # pending ink survives snapshot replacement, and IndexedDB drains cleanly.
    dropped = threading.Event()

    async def drop_teacher_ack(self, message):
        if message["type"] == "ack" and (self.actor or "").startswith("teacher:") and not dropped.is_set():
            dropped.set()
            raise Disconnected()
        return await original_send(self, message)

    with patch.object(LiveBoard, "send_json", drop_teacher_ack):
        draw_stylus_path(cdp, teacher, [(300, 360), (410, 360)])
        assert dropped.wait(5), "Server did not drop socket before ack"
        teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text(re.compile("^(Офлайн|Нет связи) · 1$"), timeout=7000)
    queued_before = queued_entries(teacher, sync_board)
    assert len(queued_before) == 1
    orig_actor = queued_before[0]["actor"]
    orig_op_id = queued_before[0]["op"]["id"]
    orig_obj_id = queued_before[0]["op"]["object"]

    # Collaborator already received the committed stroke and moves it +80px down.
    pixel(guest, (355, 360), "#275fe5")
    guest.get_by_role("button", name="Выбор", exact=True).click()
    draw(guest, (355, 360), (355, 440))
    saved(guest)
    verify(guest, sync_board, lambda data: any(
        item["id"] == orig_obj_id and item["revision"] != orig_op_id
        and all(p[1] > 420 for p in item["value"]["points"]) for item in data["objects"]
    ))

    # Draw a second stroke offline, reload teacher with durable pending writes, then reconnect.
    draw_stylus_path(cdp, teacher, [(300, 500), (410, 500)])
    queued_ops(teacher, sync_board, 2)
    pending_obj_id = queued_entries(teacher, sync_board)[1]["op"]["object"]
    teacher.reload(wait_until="domcontentloaded")
    expect(teacher.locator("#status")).to_have_text("Офлайн · 2", timeout=10000)
    pixel(teacher, (355, 500), "#275fe5")

    teacher_sent.clear()
    teacher_context.set_offline(False)
    saved(teacher)
    saved(guest)
    queued_ops(teacher, sync_board, 0)

    replayed = [f for f in teacher_sent if f["type"] == "operation" and f["data"]["id"] == orig_op_id]
    assert len(replayed) == 1, replayed
    assert replayed[0]["client"] == orig_actor
    assert replayed[0]["data"]["object"] == orig_obj_id

    # Verify collaborator's newer revision survived the stale replay AND pending offline stroke survived snapshot replacement.
    final_server = state(teacher, sync_board)["objects"]
    final_by_id = {item["id"]: item for item in final_server}
    assert final_by_id[orig_obj_id]["revision"] != orig_op_id
    assert all(p[1] > 420 for p in final_by_id[orig_obj_id]["value"]["points"])
    assert pending_obj_id in final_by_id
    assert len(final_server) == 9

    # Reload BOTH clients and assert identical WebSocket snapshots and rendered ink across server, teacher, and guest.
    teacher_recv.clear()
    guest_recv.clear()
    teacher.reload()
    guest.reload()
    saved(teacher)
    saved(guest)
    teacher_ws_objs = next(f["state"]["objects"] for f in teacher_recv if f["type"] == "state" and "objects" in f["state"])
    guest_ws_objs = next(f["state"]["objects"] for f in guest_recv if f["type"] == "state" and "objects" in f["state"])
    assert teacher_ws_objs == guest_ws_objs == final_server
    expected_pixels = [
        ((345, 140), "#275fe5", True),
        ((345, 160), "#275fe5", True),
        ((345, 180), "#275fe5", True),
        ((345, 220), "#275fe5", True),
        ((765, 180), "#14795c", True),
        ((345, 260), "#275fe5", True),
        ((345, 300), "#275fe5", True),
        ((355, 360), "#275fe5", False),
        ((355, 440), "#275fe5", True),
        ((355, 500), "#275fe5", True),
    ]
    for point, color, present in expected_pixels:
        pixel(teacher, point, color, present=present)
        pixel(guest, point, color, present=present)

    # Phase 4: Revoking a guest invite cancels/serializes pending IndexedDB snapshot saves so revoked cache stays deleted.
    revoke_board = open_temp_board("Отзыв кэша")

    def guest_cached_count(board_id):
        return guest.evaluate(
            """async (boardId) => {
                const db = await new Promise((resolve) => {
                    const r = indexedDB.open("online-desk", 2);
                    r.onsuccess = () => resolve(r.result);
                });
                return new Promise((resolve) => {
                    const r = db.transaction("boards").objectStore("boards").getAllKeys();
                    r.onsuccess = () => {
                        db.close();
                        resolve(r.result.filter((key) => String(key).startsWith(boardId + ":")).length);
                    };
                });
            }""",
            board_id,
        )

    guest.wait_for_function(
        """async (boardId) => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("boards").objectStore("boards").getAllKeys();
                r.onsuccess = () => {
                    db.close();
                    resolve(r.result.some((key) => String(key).startsWith(boardId + ":")));
                };
            });
        }""",
        arg=revoke_board,
        timeout=7000,
    )
    guest.evaluate("""() => {
        const desc = Object.getOwnPropertyDescriptor(IDBTransaction.prototype, "oncomplete");
        window.__origBoardOnComplete = desc;
        window.__heldBoardComplete = null;
        let armed = true;
        Object.defineProperty(IDBTransaction.prototype, "oncomplete", {
            configurable: true,
            get() { return desc.get.call(this); },
            set(fn) {
                if (armed && this.mode === "readwrite" && this.objectStoreNames.contains("boards")) {
                    armed = false;
                    return desc.set.call(this, (ev) => {
                        window.__heldBoardComplete = () => fn.call(this, ev);
                    });
                }
                return desc.set.call(this, fn);
            },
        });
    }""")
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")
    draw_stylus_path(cdp, teacher, [(300, 180), (390, 180)])
    saved(teacher)
    pixel(guest, (345, 180), "#275fe5")
    guest.wait_for_function("() => typeof window.__heldBoardComplete === 'function'", timeout=6000)

    # Queue a second cache save while the first completion callback is still held.
    draw_stylus_path(cdp, teacher, [(300, 220), (390, 220)])
    saved(teacher)
    pixel(guest, (345, 220), "#275fe5")
    guest.wait_for_timeout(1750)

    # Rotate the invite to deny guest access, verify cache count drops to 0 and stays 0 after releasing the callback.
    teacher.get_by_role("button", name="Ссылка ученику").click()
    teacher.get_by_role("button", name="Заменить ссылку").click()
    teacher.get_by_role("button", name="Отключить старую ссылку").click()
    expect(teacher.locator("#invite-feedback")).to_have_text("Ссылка заменена.")
    expect(guest.locator("#entrance-title")).to_have_text("Доска недоступна")
    for _ in range(40):
        if guest_cached_count(revoke_board) == 0:
            break
        guest.wait_for_timeout(50)
    assert guest_cached_count(revoke_board) == 0

    guest.evaluate("""() => {
        if (window.__origBoardOnComplete) {
            Object.defineProperty(IDBTransaction.prototype, "oncomplete", window.__origBoardOnComplete);
        }
        const release = window.__heldBoardComplete;
        window.__heldBoardComplete = null;
        if (release) release();
    }""")
    guest.wait_for_timeout(300)
    assert guest_cached_count(revoke_board) == 0

    assert not errors, errors
    teacher_context.close()
    guest_context.close()


def check_ws_delta_reconnect(browser, url):
    teacher_context = browser.new_context(viewport={"width": 1200, "height": 780})
    guest_context = browser.new_context(viewport={"width": 1200, "height": 780})
    teacher = teacher_context.new_page()
    guest = guest_context.new_page()
    errors = []
    teacher.on("pageerror", lambda error: errors.append(str(error)))
    guest.on("pageerror", lambda error: errors.append(str(error)))

    teacher_sockets = []
    guest_sockets = []

    def track(store):
        def on_socket(socket):
            entry = {"sent": [], "recv": []}
            store.append(entry)
            socket.on("framesent", lambda payload: entry["sent"].append(json.loads(payload)))
            socket.on("framereceived", lambda payload: entry["recv"].append(json.loads(payload)))
        return on_socket

    teacher.on("websocket", track(teacher_sockets))
    guest.on("websocket", track(guest_sockets))

    teacher.goto(url + "/teacher")
    teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
    teacher.get_by_role("button", name="Войти").click()
    teacher.get_by_role("link", name="Мои доски").click()
    teacher.get_by_role("button", name="Новая доска").click()
    teacher.get_by_label("Название", exact=True).fill("Дельта-синхронизация")
    teacher.get_by_role("button", name="Сохранить", exact=True).click()
    saved(teacher)
    board = urlparse(teacher.url).path.split("/")[-1]
    teacher.get_by_role("button", name="Ссылка ученику").click()
    invite_url = teacher.get_by_label("Адрес доски").input_value()
    teacher.get_by_role("button", name="Закрыть").click()
    guest.goto(invite_url)
    saved(guest)

    # Initial hello must not send cursor/resume; server returns full snapshot at cursor 0.
    first_hello = next(f for f in teacher_sockets[-1]["sent"] if f["type"] == "hello")
    first_state = next(f["state"] for f in teacher_sockets[-1]["recv"] if f["type"] == "state")
    assert "cursor" not in first_hello and "resume" not in first_hello, first_hello
    assert "objects" in first_state and first_state["cursor"] == 0 and first_state.get("resume"), first_state

    # Reconnect at cursor 0 (empty board at head): delta-only empty events, no objects.
    before_count = len(teacher_sockets)
    teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text("Нет связи")
    teacher_context.set_offline(False)
    saved(teacher)
    assert len(teacher_sockets) > before_count
    zero_hello = next(f for f in teacher_sockets[-1]["sent"] if f["type"] == "hello")
    zero_state = next(f["state"] for f in teacher_sockets[-1]["recv"] if f["type"] == "state")
    assert zero_hello.get("cursor") == 0 and zero_hello.get("resume") == first_state["resume"], zero_hello
    assert "objects" not in zero_state and zero_state.get("events") == [] and zero_state["cursor"] == 0, zero_state

    # Draw stroke 1, then drop before ack on stroke 2 while guest commits stroke 3 and holds live preview stroke 5.
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")
    draw(teacher, (340, 180), (440, 180))
    saved(teacher)
    pixel(guest, (390, 180), "#275fe5")

    cursor_before_drop = next(
        f["state"]["cursor"] for f in reversed(teacher_sockets[-1]["recv"]) if f["type"] == "state"
    )
    original_send = LiveBoard.send_json
    dropped = threading.Event()

    async def drop_teacher_ack(self, message):
        if (self.actor or "").startswith("teacher:") and not dropped.is_set():
            if message["type"] == "state":
                return
            if message["type"] == "ack":
                dropped.set()
                raise Disconnected()
        return await original_send(self, message)

    with patch.object(LiveBoard, "send_json", drop_teacher_ack):
        draw(teacher, (340, 240), (440, 240))
        assert dropped.wait(5), "Server did not drop socket before ack"
        teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text(re.compile("^(Офлайн|Нет связи) · 1$"), timeout=7000)
    pixel(guest, (390, 240), "#275fe5")

    guest.get_by_role("button", name="Перо", exact=True).click()
    guest.get_by_role("button", name="Зелёный", exact=True).click()
    guest.get_by_label("Толщина пера").select_option("8")
    draw(guest, (680, 180), (780, 180))
    saved(guest)

    # Teacher draws an offline stroke while disconnected.
    draw(teacher, (340, 300), (440, 300))
    queued_ops(teacher, board, 2)

    # Guest starts a live preview stroke (held down) right before teacher reconnects.
    draw(guest, (680, 260), (780, 260), release=False)
    before_reconnect = len(teacher_sockets)
    teacher_context.set_offline(False)
    saved(teacher)
    pixel(teacher, (730, 260), "#14795c")
    guest.mouse.up()
    saved(guest)
    verify(teacher, board, lambda data: len(data["objects"]) == 5)
    verify(guest, board, lambda data: len(data["objects"]) == 5)

    assert len(teacher_sockets) > before_reconnect
    reconn_hello = next(f for f in teacher_sockets[-1]["sent"] if f["type"] == "hello")
    reconn_first = next(f for f in teacher_sockets[-1]["recv"] if f["type"] == "state")
    assert reconn_hello.get("cursor") == cursor_before_drop and cursor_before_drop >= 1, reconn_hello
    assert isinstance(reconn_hello.get("resume"), str) and reconn_hello["resume"], reconn_hello
    assert "objects" not in reconn_first["state"], reconn_first["state"]
    reconn_events = reconn_first["state"].get("events", [])
    assert len(reconn_events) >= 2, reconn_first["state"]
    assert [ev["seq"] for ev in reconn_events] == list(range(reconn_hello["cursor"] + 1, reconn_first["state"]["cursor"] + 1)), reconn_first["state"]
    assert reconn_first["state"]["participants"] == 2
    assert reconn_first["preview"]["replace"], reconn_first["preview"]

    # Guest delta reconnect + follow notification still work seamlessly.
    guest_before = len(guest_sockets)
    guest_context.set_offline(True)
    expect(guest.locator("#status")).to_have_text("Нет связи")
    guest_context.set_offline(False)
    saved(guest)
    assert len(guest_sockets) > guest_before
    guest_hello = next(f for f in guest_sockets[-1]["sent"] if f["type"] == "hello")
    guest_first = next(f["state"] for f in guest_sockets[-1]["recv"] if f["type"] == "state")
    assert isinstance(guest_hello.get("cursor"), int) and guest_hello.get("resume"), guest_hello
    assert "objects" not in guest_first and guest_first.get("events") == [], guest_first
    teacher.locator("#follow-me").click()
    expect(guest.locator("#board-notice")).to_contain_text("Преподаватель показал свой экран")

    # Corrupted/stale resume token falls back cleanly to a full snapshot, then subsequent reconnect uses delta sync again.
    teacher.evaluate("""() => {
        const origSend = WebSocket.prototype.send;
        let armed = true;
        WebSocket.prototype.send = function(data) {
            if (armed && typeof data === "string") {
                try {
                    const parsed = JSON.parse(data);
                    if (parsed.type === "hello" && parsed.resume) {
                        armed = false;
                        parsed.resume = "stale-invalid-resume-token";
                        return origSend.call(this, JSON.stringify(parsed));
                    }
                } catch {}
            }
            return origSend.call(this, data);
        };
    }""")
    before_fallback = len(teacher_sockets)
    teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text("Нет связи")
    teacher_context.set_offline(False)
    saved(teacher)
    assert len(teacher_sockets) > before_fallback
    fb_hello = next(f for f in teacher_sockets[-1]["sent"] if f["type"] == "hello")
    fb_state = next(f["state"] for f in teacher_sockets[-1]["recv"] if f["type"] == "state")
    assert fb_hello.get("resume") == "stale-invalid-resume-token", fb_hello
    assert "objects" in fb_state and len(fb_state["objects"]) == 5 and "events" not in fb_state, fb_state

    before_recovered = len(teacher_sockets)
    teacher_context.set_offline(True)
    expect(teacher.locator("#status")).to_have_text("Нет связи")
    teacher_context.set_offline(False)
    saved(teacher)
    assert len(teacher_sockets) > before_recovered
    rec_hello = next(f for f in teacher_sockets[-1]["sent"] if f["type"] == "hello")
    rec_state = next(f["state"] for f in teacher_sockets[-1]["recv"] if f["type"] == "state")
    assert rec_hello.get("resume") == fb_state["resume"], rec_hello
    assert "objects" not in rec_state and rec_state.get("events") == [], rec_state

    # Offline reload from IndexedDB cache must not echo cursor/resume before receiving server state.
    teacher.wait_for_function("""async (boardId) => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("boards").objectStore("boards").getAllKeys();
            r.onsuccess = () => {
                db.close();
                resolve(r.result.some((key) => String(key).startsWith(boardId + ":")));
            };
        });
    }""", arg=board, timeout=7000)
    teacher_context.set_offline(True)
    teacher.reload(wait_until="domcontentloaded")
    expect(teacher.locator("#status")).to_have_text(re.compile("^(Офлайн|Нет связи)$"), timeout=10000)
    before_cache_online = len(teacher_sockets)
    teacher_context.set_offline(False)
    saved(teacher)
    assert len(teacher_sockets) > before_cache_online
    cache_hello = next(f for f in teacher_sockets[-1]["sent"] if f["type"] == "hello")
    cache_state = next(f["state"] for f in teacher_sockets[-1]["recv"] if f["type"] == "state")
    assert "cursor" not in cache_hello and "resume" not in cache_hello, cache_hello
    assert "objects" in cache_state and len(cache_state["objects"]) == 5, cache_state

    assert not errors, errors
    teacher_context.close()
    guest_context.close()


def check_image_pinning(browser, url):
    teacher_context = browser.new_context(viewport={"width": 1200, "height": 780}, has_touch=True)
    guest_context = browser.new_context(viewport={"width": 1200, "height": 780})
    teacher = teacher_context.new_page()
    guest = guest_context.new_page()
    cdp = teacher_context.new_cdp_session(teacher)
    errors = []
    teacher.on("pageerror", lambda error: errors.append(str(error)))
    guest.on("pageerror", lambda error: errors.append(str(error)))

    teacher.goto(url + "/teacher")
    teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
    teacher.get_by_role("button", name="Войти").click()
    teacher.get_by_role("link", name="Мои доски").click()
    teacher.get_by_role("button", name="Новая доска").click()
    teacher.get_by_label("Название", exact=True).fill("Закрепление фото")
    teacher.get_by_role("button", name="Сохранить", exact=True).click()
    saved(teacher)
    board = urlparse(teacher.url).path.split("/")[-1]
    teacher.get_by_role("button", name="Ссылка ученику").click()
    invite_url = teacher.get_by_label("Адрес доски").input_value()
    teacher.get_by_role("button", name="Закрыть").click()
    guest.goto(invite_url)
    saved(guest)

    # Draw a red stroke across the center BEFORE uploading the image.
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Красный", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")
    draw(teacher, (520, 350), (680, 350))
    saved(teacher)
    pixel(teacher, (600, 350), "#c53947")

    # Upload an orange PNG centered over the red stroke; unpinned image covers the earlier stroke.
    png = teacher.evaluate("""() => {
        const image = document.createElement("canvas");
        image.width = 240;
        image.height = 160;
        const ctx = image.getContext("2d");
        ctx.fillStyle = "#e89f26";
        ctx.fillRect(0, 0, image.width, image.height);
        return image.toDataURL().split(",")[1];
    }""")
    teacher.locator("#image-file").set_input_files({"name": "problem.png", "mimeType": "image/png", "buffer": b64decode(png)})
    verify(teacher, board, lambda data: any(obj["value"]["type"] == "image" for obj in data["objects"]))
    verify(guest, board, lambda data: any(obj["value"]["type"] == "image" for obj in data["objects"]))
    saved(teacher)

    def get_image(page):
        return next(obj["value"] for obj in state(page, board)["objects"] if obj["value"]["type"] == "image")

    img = get_image(teacher)
    x, y, w, h = img["x"], img["y"], img["w"], img["h"]
    assert not img.get("pinned")
    pixel(teacher, (600, 350), "#e89f26")
    expect(teacher.locator("#pin-image")).to_be_hidden()

    # Select image -> pin button appears ("Закрепить") -> pin it.
    teacher.get_by_role("button", name="Выбор", exact=True).click()
    teacher.mouse.click(*canvas_point(teacher, x + 30, y + 30))
    pin_btn = teacher.locator("#pin-image")
    expect(pin_btn).to_be_visible()
    expect(pin_btn).to_have_text("📌Закрепить")
    expect(pin_btn).to_have_attribute("aria-pressed", "false")
    expect(teacher.locator("#erase")).to_be_enabled()
    teacher.get_by_role("button", name="Закрепить", exact=True).click()
    expect(pin_btn).to_have_attribute("aria-pressed", "true")
    expect(teacher.get_by_role("button", name="Открепить", exact=True)).to_be_visible()
    expect(teacher.locator("#erase")).to_be_disabled()
    saved(teacher)
    verify(guest, board, lambda data: any(obj["value"]["type"] == "image" and obj["value"].get("pinned") is True for obj in data["objects"]))

    # Pinned image now renders beneath the earlier red stroke on both clients.
    pixel(teacher, (600, 350), "#c53947")
    pixel(guest, (600, 350), "#c53947")

    # Persistence across reload.
    teacher.reload()
    saved(teacher)
    assert get_image(teacher).get("pinned") is True
    pixel(teacher, (600, 350), "#c53947")

    # Draw two blue strokes over the pinned image.
    teacher.get_by_role("button", name="Перо", exact=True).click()
    teacher.get_by_role("button", name="Синий", exact=True).click()
    teacher.get_by_label("Толщина пера").select_option("8")
    draw(teacher, (x + 35, y + 30), (x + 115, y + 30))
    draw(teacher, (x + 35, y + 130), (x + 115, y + 130))
    saved(teacher)
    pixel(teacher, (x + 75, y + 30), "#275fe5")
    pixel(teacher, (x + 75, y + 130), "#275fe5")

    # Marquee drag starting INSIDE the pinned image selects stroke 1 without moving the image.
    teacher.get_by_role("button", name="Выбор", exact=True).click()
    draw(teacher, (x + 15, y + 12), (x + 135, y + 50))
    expect(pin_btn).to_be_hidden()
    expect(teacher.locator("#erase")).to_be_enabled()
    # Additive Shift+marquee starting over the pinned image adds stroke 2 without selecting the image.
    teacher.keyboard.down("Shift")
    draw(teacher, (x + 15, y + 110), (x + 135, y + 148))
    teacher.keyboard.up("Shift")
    # Drag selected overlaid handwriting +260px right; pinned image stays fixed.
    draw(teacher, (x + 75, y + 30), (x + 335, y + 30))
    saved(teacher)
    pixel(teacher, (x + 335, y + 30), "#275fe5")
    pixel(teacher, (x + 335, y + 130), "#275fe5")
    pixel(teacher, (x + 75, y + 30), "#e89f26")
    assert (get_image(teacher)["x"], get_image(teacher)["y"], get_image(teacher)["w"], get_image(teacher)["h"]) == (x, y, w, h)

    # Explicit click selects pinned image; resize handle and Delete/Backspace cannot modify or remove it.
    teacher.mouse.click(*canvas_point(teacher, x + 30, y + 80))
    expect(teacher.get_by_role("button", name="Открепить", exact=True)).to_be_visible()
    expect(teacher.locator("#erase")).to_be_disabled()
    draw(teacher, (x + w + 5, y + h + 5), (x + w + 65, y + h + 45))
    teacher.keyboard.press("Delete")
    teacher.keyboard.press("Backspace")
    saved(teacher)
    assert (get_image(teacher)["x"], get_image(teacher)["y"], get_image(teacher)["w"], get_image(teacher)["h"]) == (x, y, w, h)

    # Bulk marquee across pinned image + red stroke and Delete removes only the red stroke, keeping the pinned image.
    draw(teacher, (x - 25, y - 25), (x + w + 25, y + h + 25))
    expect(teacher.locator("#erase")).to_be_enabled()
    teacher.locator("#erase").click()
    saved(teacher)
    pixel(teacher, (600, 350), "#e89f26")
    verify(teacher, board, lambda data: len(data["objects"]) == 3 and any(obj["value"]["type"] == "image" and obj["value"].get("pinned") is True for obj in data["objects"]))

    # Cross-client toggle + live refresh of selected button + undo/redo sync.
    teacher.mouse.click(*canvas_point(teacher, x + 30, y + 80))
    expect(teacher.get_by_role("button", name="Открепить", exact=True)).to_be_visible()
    guest.get_by_role("button", name="Выбор", exact=True).click()
    guest.mouse.click(*canvas_point(guest, x + 30, y + 80))
    expect(guest.get_by_role("button", name="Открепить", exact=True)).to_be_visible()
    guest.get_by_role("button", name="Открепить", exact=True).click()
    saved(guest)
    expect(guest.get_by_role("button", name="Закрепить", exact=True)).to_be_visible()
    expect(teacher.get_by_role("button", name="Закрепить", exact=True)).to_be_visible(timeout=7000)
    expect(teacher.locator("#erase")).to_be_enabled()

    # Guest undo re-pins; teacher's selected button refreshes to "Открепить".
    guest.get_by_role("button", name="Отмена", exact=True).click()
    saved(guest)
    expect(guest.get_by_role("button", name="Открепить", exact=True)).to_be_visible()
    expect(teacher.get_by_role("button", name="Открепить", exact=True)).to_be_visible(timeout=7000)
    expect(teacher.locator("#erase")).to_be_disabled()

    # Touch & navigation gestures cannot move a pinned image.
    teacher.get_by_role("button", name="Перо", exact=True).click()
    gestures = teacher.get_by_role("button", name="Жесты", exact=True)
    gestures.click()
    draw(teacher, (x + 60, y + 60), (x + 120, y + 90))
    drag_with_touch(cdp, teacher, (x + 120, y + 90), (x + 60, y + 60))
    assert (get_image(teacher)["x"], get_image(teacher)["y"]) == (x, y)
    gestures.click()

    # Guest redo unpins again; verify mid-drag remote pin race excludes pinned image without rejecting stroke move.
    guest.get_by_role("button", name="Повтор", exact=True).click()
    saved(guest)
    verify(teacher, board, lambda data: any(obj["value"]["type"] == "image" and not obj["value"].get("pinned") for obj in data["objects"]))
    teacher.get_by_role("button", name="Выбор", exact=True).click()
    # Marquee-select both the unpinned image and the upper blue stroke, then drag down without releasing.
    draw(teacher, (x - 20, y - 20), (x + 385, y + 50))
    draw(teacher, (x + 335, y + 30), (x + 335, y + 90), release=False)
    pixel(teacher, (x + 60, y + 10), "#e89f26", present=False)
    pixel(teacher, (x + 60, y + h + 30), "#e89f26")
    pixel(teacher, (x + 335, y + 90), "#275fe5")
    # While teacher is still dragging, guest pins the image; teacher drops the pin from preview and commits only the stroke.
    expect(guest.get_by_role("button", name="Закрепить", exact=True)).to_be_visible()
    guest.get_by_role("button", name="Закрепить", exact=True).click()
    saved(guest)
    verify(teacher, board, lambda data: any(obj["value"]["type"] == "image" and obj["value"].get("pinned") is True for obj in data["objects"]))
    pixel(teacher, (x + 60, y + 10), "#e89f26")
    pixel(teacher, (x + 60, y + h + 30), "#e89f26", present=False)
    pixel(teacher, (x + 335, y + 90), "#275fe5")
    teacher.mouse.up()
    saved(teacher)
    pixel(teacher, (x + 335, y + 90), "#275fe5")
    pixel(guest, (x + 335, y + 90), "#275fe5")
    pixel(guest, (x + 335, y + 30), "#275fe5", present=False)
    race_img = get_image(teacher)
    assert (race_img["x"], race_img["y"], race_img["w"], race_img["h"], race_img.get("pinned")) == (x, y, w, h, True), race_img

    # Guest unpins again; teacher can now move, resize, and delete the image.
    guest.get_by_role("button", name="Открепить", exact=True).click()
    saved(guest)
    verify(teacher, board, lambda data: any(obj["value"]["type"] == "image" and not obj["value"].get("pinned") for obj in data["objects"]))
    draw(teacher, (x + 60, y + 60), (x + 120, y + 90))
    saved(teacher)
    moved = get_image(teacher)
    assert (moved["x"], moved["y"]) == (x + 60, y + 30), moved
    draw(teacher, (moved["x"] + w + 5, moved["y"] + h + 5), (moved["x"] + w + 55, moved["y"] + h + 35))
    saved(teacher)
    resized = get_image(teacher)
    assert resized["w"] > w and resized["h"] > h, resized
    teacher.locator("#erase").click()
    saved(teacher)
    verify(guest, board, lambda data: not any(obj["value"]["type"] == "image" for obj in data["objects"]))

    assert not errors, errors
    teacher_context.close()
    guest_context.close()


def snapshot_count(page):
    return page.evaluate("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("boards").objectStore("boards").count();
            r.onsuccess = () => { db.close(); resolve(r.result); };
        });
    }""")


def queue_count(page):
    return page.evaluate("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("queue").objectStore("queue").count();
            r.onsuccess = () => { db.close(); resolve(r.result); };
        });
    }""")


def check_guest_links_and_revocation(browser, url):
    teacher_ctx = browser.new_context(viewport={"width": 1200, "height": 780})
    viewer_ctx = browser.new_context(viewport={"width": 1100, "height": 760})
    editor_ctx = browser.new_context(viewport={"width": 1100, "height": 760})
    default_ctx = browser.new_context(viewport={"width": 1100, "height": 760})
    teacher = teacher_ctx.new_page()
    viewer = viewer_ctx.new_page()
    editor = editor_ctx.new_page()
    default_guest = default_ctx.new_page()
    errors = []
    for p in (teacher, viewer, editor, default_guest):
        p.on("pageerror", lambda err: errors.append(str(err)))

    # Teacher logs in, creates two students, creates a board and two lessons.
    teacher.goto(url + "/teacher")
    teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
    teacher.get_by_role("button", name="Войти").click()
    expect(teacher.get_by_role("link", name="Ученики")).to_be_visible(timeout=7000)

    teacher.goto(url + "/students")
    for name, username in (("Алиса", "alice_links"), ("Борис", "boris_links")):
        teacher.get_by_role("button", name="Добавить ученика").click()
        teacher.get_by_label("Имя ученика").fill(name)
        teacher.get_by_label("Логин", exact=True).fill(username)
        teacher.get_by_role("button", name="Добавить", exact=True).click()
        expect(teacher.locator("#roster-list")).to_contain_text(name)

    teacher.goto(url + "/teacher?section=boards")
    teacher.get_by_role("button", name="Новая доска").click()
    teacher.get_by_label("Название", exact=True).fill("Геометрия")
    teacher.get_by_role("button", name="Сохранить", exact=True).click()
    saved(teacher)
    root_id = urlparse(teacher.url).path.split("/")[-1]

    # Assign Alice to the board.
    teacher.get_by_role("button", name="Ученик", exact=True).click()
    teacher.get_by_label("Выберите ученика").select_option(label="Алиса (alice_links)")
    teacher.get_by_role("button", name="Сохранить", exact=True).click()
    expect(teacher.locator("#assignment-dialog")).to_be_hidden()

    # Create Lesson 1 and Lesson 2.
    teacher.locator("#board-lessons").click()
    teacher.get_by_label("Тема нового занятия").fill("Треугольники")
    teacher.get_by_role("button", name="Создать занятие").click()
    expect(teacher.locator("#board-title")).to_have_text("Треугольники", timeout=7000)
    saved(teacher)
    lesson1_id = urlparse(teacher.url).path.split("/")[-1]
    teacher.get_by_role("button", name="Синий", exact=True).click()
    draw(teacher, (380, 220), (490, 220))
    saved(teacher)

    teacher.locator("#board-lessons").click()
    teacher.get_by_label("Тема нового занятия").fill("Окружности")
    teacher.get_by_role("button", name="Создать занятие").click()
    expect(teacher.locator("#board-title")).to_have_text("Окружности", timeout=7000)
    saved(teacher)
    lesson2_id = urlparse(teacher.url).path.split("/")[-1]

    # Open Invite dialog: create lesson1 edit link and lesson1 view link.
    teacher.get_by_role("button", name="Ссылка ученику").click()
    default_url = teacher.get_by_label("Адрес доски").input_value()
    expect(teacher.locator("#invite-scope")).to_be_visible()

    teacher.locator("#invite-scope").select_option("lesson")
    teacher.locator("#invite-lesson").select_option(lesson1_id)
    teacher.locator("#invite-mode").select_option("edit")
    teacher.locator("#invite-create").click()
    expect(teacher.locator("#invite-feedback")).to_have_text("Ссылка создана.")

    teacher.locator("#invite-scope").select_option("lesson")
    teacher.locator("#invite-lesson").select_option(lesson1_id)
    teacher.locator("#invite-mode").select_option("view")
    teacher.locator("#invite-create").click()
    expect(teacher.locator("#invite-links-list .invite-link-card")).to_have_count(2)

    lesson_edit_card = teacher.locator('#invite-links-list .invite-link-card[data-link-scope="lesson"][data-link-mode="edit"]')
    lesson_view_card = teacher.locator('#invite-links-list .invite-link-card[data-link-scope="lesson"][data-link-mode="view"]')
    lesson_edit_url = lesson_edit_card.locator("input").input_value()
    lesson_view_url = lesson_view_card.locator("input").input_value()
    assert f"/join/{lesson1_id}?lesson=1#" in lesson_edit_url
    assert f"/join/{lesson1_id}?lesson=1#" in lesson_view_url
    lesson_edit_token = lesson_edit_url.split("#", 1)[1]
    lesson_view_token = lesson_view_url.split("#", 1)[1]
    teacher.get_by_role("button", name="Закрыть", exact=True).click()

    # Create a future Lesson 3 AFTER lesson links were created.
    teacher.locator("#board-lessons").click()
    teacher.get_by_label("Тема нового занятия").fill("Будущие векторы")
    teacher.get_by_role("button", name="Создать занятие").click()
    expect(teacher.locator("#board-title")).to_have_text("Будущие векторы", timeout=7000)
    saved(teacher)
    lesson3_id = urlparse(teacher.url).path.split("/")[-1]

    # Navigate teacher back to Lesson 1 for live collaboration with viewer & editor.
    teacher.goto(url + f"/board/{lesson1_id}?lesson=1")
    saved(teacher)

    # Open lesson-only edit link: routes directly to lesson1, hides lessons button, allows editing.
    editor.goto(lesson_edit_url)
    saved(editor)
    expect(editor.locator("#board-title")).to_have_text("Треугольники")
    expect(editor.locator("#board-lessons")).to_be_hidden()
    expect(editor.locator("#readonly-badge")).to_be_hidden()
    editor.get_by_role("button", name="Зелёный", exact=True).click()
    draw(editor, (380, 290), (490, 290))
    saved(editor)
    pixel(teacher, (435, 290), "#14795c")

    # Queue an offline edit on lesson1, close the tab, reconnect, then probe forbidden scopes with the same token:
    # scope denial MUST return 403 while preserving authorized lesson1 snapshot and queued edit in IndexedDB.
    editor.wait_for_function("() => Boolean(navigator.serviceWorker.controller)")
    editor.wait_for_function("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("boards").objectStore("boards").count();
            r.onsuccess = () => { db.close(); resolve(r.result >= 1); };
        });
    }""")
    editor_ctx.set_offline(True)
    expect(editor.locator("#status")).to_have_text("Нет связи")
    editor.get_by_role("button", name="Синий", exact=True).click()
    draw(editor, (380, 360), (490, 360))
    editor.wait_for_function("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("queue").objectStore("queue").count();
            r.onsuccess = () => { db.close(); resolve(r.result === 1); };
        });
    }""")
    editor.close()
    editor_ctx.set_offline(False)

    # Lesson-only link MUST reject root, sibling lesson2, and newly created future lesson3 without wiping local data.
    probe = editor_ctx.new_page()
    probe.on("pageerror", lambda err: errors.append(str(err)))
    for forbidden_url in (
        url + f"/join/{root_id}#{lesson_edit_token}",
        url + f"/join/{lesson2_id}?lesson=1#{lesson_edit_token}",
        url + f"/join/{lesson3_id}?lesson=1#{lesson_edit_token}",
        url + f"/join/{uuid.uuid4()}?lesson=1#{lesson_edit_token}",
    ):
        probe.goto(forbidden_url)
        expect(probe.locator("#entrance-title")).to_have_text("Доска недоступна", timeout=7000)
        assert queue_count(probe) == 1
        assert snapshot_count(probe) >= 1
    probe.close()

    # Reopening the authorized lesson flushes the preserved offline edit cleanly.
    editor = editor_ctx.new_page()
    editor.on("pageerror", lambda err: errors.append(str(err)))
    editor.goto(lesson_edit_url)
    saved(editor)
    pixel(teacher, (435, 360), "#275fe5")
    editor.wait_for_function("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("queue").objectStore("queue").count();
            r.onsuccess = () => { db.close(); resolve(r.result === 0); };
        });
    }""")

    # Open lesson-only view link: verify UI/canvas view-only enforcement + pan/zoom/live updates/follow.
    viewer.goto(lesson_view_url)
    saved(viewer)
    expect(viewer.locator("#board-title")).to_have_text("Треугольники")
    expect(viewer.locator("#readonly-badge")).to_be_visible()
    expect(viewer.locator("#readonly-badge")).to_have_text("Только просмотр")
    expect(viewer.locator("#board-lessons")).to_be_hidden()
    for selector in (
        'button[data-tool="pen"]', 'button[data-tool="highlighter"]', 'button[data-tool="eraser"]',
        'button[data-tool="text"]', 'button[data-tool="select"]', "#add-image", "#navigation-gestures",
        "#undo", "#redo", ".shape-row", ".tool-options",
    ):
        expect(viewer.locator(selector)).to_be_hidden()
    expect(viewer.locator('button[data-tool="hand"]')).to_have_attribute("aria-pressed", "true")
    expect(viewer.locator('button[data-tool="laser"]')).to_be_visible()

    # Dragging in viewer pans (does not draw); shortcuts (P, Ctrl+Z, Delete) do not edit.
    before_count = len(state(teacher, lesson1_id)["objects"])
    viewer.keyboard.press("KeyP")
    expect(viewer.locator('button[data-tool="hand"]')).to_have_attribute("aria-pressed", "true")
    draw(viewer, (500, 350), (580, 390))
    viewer.keyboard.press("ControlOrMeta+z")
    viewer.keyboard.press("Delete")
    viewer.locator("#zoom-in").click()
    expect(viewer.locator("#zoom-reset")).not_to_have_text("100%")
    assert len(state(teacher, lesson1_id)["objects"]) == before_count

    # Live state updates (e.g. teacher changing the lesson grid) MUST NOT abort an active pan gesture in viewer.
    start_cam = viewer.evaluate(f"() => JSON.parse(localStorage.getItem('desk-cam:{lesson1_id}') || '{{\"x\":0,\"y\":0,\"scale\":1}}')")
    initial_grid_label = viewer.locator("#grid-mode").text_content()
    p0 = canvas_point(viewer, 500, 350)
    p1 = canvas_point(viewer, 560, 370)
    p2 = canvas_point(viewer, 640, 410)
    viewer.mouse.move(*p0)
    viewer.mouse.down()
    viewer.mouse.move(*p1, steps=3)
    expect(viewer.locator("#canvas")).to_have_attribute("data-dragging", "")
    teacher.locator("#grid-mode").click()
    expect(viewer.locator("#grid-mode")).not_to_have_text(initial_grid_label, timeout=7000)
    expect(viewer.locator("#canvas")).to_have_attribute("data-dragging", "")
    viewer.mouse.move(*p2, steps=4)
    viewer.mouse.up()
    end_cam = viewer.evaluate(f"() => JSON.parse(localStorage.getItem('desk-cam:{lesson1_id}') || '{{\"x\":0,\"y\":0,\"scale\":1}}')")
    assert abs((end_cam["x"] - start_cam["x"]) - 140) <= 5, (start_cam, end_cam)
    assert abs((end_cam["y"] - start_cam["y"]) - 60) <= 5, (start_cam, end_cam)

    # Teacher draws live and calls "Позвать" (follow) -> viewer sees live update & follow notice.
    teacher.get_by_role("button", name="Красный", exact=True).click()
    draw(teacher, (540, 260), (650, 260))
    saved(teacher)
    verify(teacher, lesson1_id, lambda data: len(data["objects"]) == before_count + 1)
    teacher.locator("#follow-me").click()
    expect(viewer.locator("#board-notice")).to_contain_text("Преподаватель показал свой экран.", timeout=7000)

    # Offline cache preserves view-only mode on offline reload.
    viewer.wait_for_function("() => Boolean(navigator.serviceWorker.controller)")
    viewer.wait_for_function("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("boards").objectStore("boards").count();
            r.onsuccess = () => { db.close(); resolve(r.result >= 1); };
        });
    }""")
    viewer_ctx.set_offline(True)
    viewer.reload(wait_until="domcontentloaded")
    expect(viewer.locator("#readonly-badge")).to_be_visible(timeout=7000)
    expect(viewer.locator('button[data-tool="pen"]')).to_be_hidden()
    expect(viewer.locator('button[data-tool="hand"]')).to_have_attribute("aria-pressed", "true")
    viewer_ctx.set_offline(False)
    saved(viewer)

    # Wrong-scope access with viewer token preserves authorized lesson1 snapshot in IndexedDB.
    vprobe = viewer_ctx.new_page()
    vprobe.on("pageerror", lambda err: errors.append(str(err)))
    vprobe.goto(url + f"/join/{root_id}#{lesson_view_token}")
    expect(vprobe.locator("#entrance-title")).to_have_text("Доска недоступна", timeout=7000)
    assert snapshot_count(vprobe) >= 1
    vprobe.close()

    # Revoke ONLY the lesson-view link -> viewer is evicted & its snapshot cleared; editor stays alive!
    teacher.get_by_role("button", name="Ссылка ученику").click()
    expect(lesson_view_card).to_be_visible()
    lesson_view_card.get_by_role("button", name="Отключить").click()
    expect(teacher.locator("#invite-feedback")).to_have_text("Ссылка отключена.")
    teacher.get_by_role("button", name="Закрыть", exact=True).click()

    expect(viewer.locator("#entrance-title")).to_have_text("Доска недоступна", timeout=7000)
    viewer.wait_for_function("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("boards").objectStore("boards").count();
            r.onsuccess = () => { db.close(); resolve(r.result === 0); };
        });
    }""")
    expect(editor.locator("#status")).to_have_text("Сохранено")

    # Student-change guest-link revocation prompt in assignment-dialog.
    default_guest.goto(default_url)
    saved(default_guest)
    default_guest.wait_for_function("""async () => {
        const db = await new Promise((resolve) => {
            const r = indexedDB.open("online-desk", 2);
            r.onsuccess = () => resolve(r.result);
        });
        return new Promise((resolve) => {
            const r = db.transaction("boards").objectStore("boards").count();
            r.onsuccess = () => { db.close(); resolve(r.result >= 1); };
        });
    }""")

    # Change student Alice -> Bob WITHOUT checking revoke checkbox: warning shown, guest stays alive.
    teacher.get_by_role("button", name="Ученик", exact=True).click()
    expect(teacher.locator("#assignment-guest-warning")).to_be_hidden()
    teacher.get_by_label("Выберите ученика").select_option(label="Борис (boris_links)")
    expect(teacher.locator("#assignment-guest-warning")).to_be_visible()
    expect(teacher.locator("#assignment-guest-warning-text")).to_contain_text("занятия")
    expect(teacher.locator("#assignment-revoke-links")).not_to_be_checked()
    teacher.get_by_role("button", name="Сохранить", exact=True).click()
    expect(teacher.locator("#assignment-dialog")).to_be_hidden()
    expect(default_guest.locator("#status")).to_have_text("Сохранено")
    expect(editor.locator("#status")).to_have_text("Сохранено")

    # Unassign student WITH revoke checkbox checked: BOTH default guest AND lesson editor evicted + snapshots cleared!
    teacher.get_by_role("button", name="Ученик", exact=True).click()
    teacher.get_by_label("Выберите ученика").select_option("")
    expect(teacher.locator("#assignment-guest-warning")).to_be_visible()
    teacher.locator("#assignment-revoke-links").check()
    teacher.get_by_role("button", name="Сохранить", exact=True).click()
    expect(teacher.locator("#assignment-dialog")).to_be_hidden()

    for evicted in (default_guest, editor):
        expect(evicted.locator("#entrance-title")).to_have_text("Доска недоступна", timeout=7000)
        evicted.wait_for_function("""async () => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("boards").objectStore("boards").count();
                r.onsuccess = () => { db.close(); resolve(r.result === 0); };
            });
        }""")
        assert snapshot_count(evicted) == 0

    assert not errors, errors
    for ctx in (teacher_ctx, viewer_ctx, editor_ctx, default_ctx):
        ctx.close()


def main():
    with tempfile.TemporaryDirectory() as temporary, serve(Path(temporary) / "desk.sqlite3", PASSWORD) as url, sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("DESK_TEST_CHANNEL") or None)
        teacher_context = browser.new_context(viewport={"width": 1200, "height": 780})
        guest_context = browser.new_context(viewport={"width": 1100, "height": 760})
        teacher = teacher_context.new_page()
        guest = guest_context.new_page()
        errors = []
        sent, received = [], []
        teacher.on("websocket", lambda socket: socket.on("framesent", lambda frame: sent.append(json.loads(frame))))
        guest.on("websocket", lambda socket: socket.on("framereceived", lambda frame: received.append(json.loads(frame))))
        teacher.on("pageerror", lambda error: errors.append(str(error)))
        guest.on("pageerror", lambda error: errors.append(str(error)))

        teacher.goto(url + "/teacher")
        teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher.get_by_role("button", name="Войти").click()
        teacher.get_by_role("link", name="Мои доски").click()
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название", exact=True).fill("Алгебра")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        saved(teacher)
        expect(teacher.get_by_role("button", name="Жесты", exact=True)).to_have_attribute("aria-pressed", "false")
        teacher.get_by_role("button", name="Переименовать доску").click()
        teacher.get_by_label("Название", exact=True).fill("Алгебра · уравнения")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        expect(teacher.locator("#board-title")).to_have_text("Алгебра · уравнения")
        teacher.get_by_role("button", name="Ссылка ученику").click()
        invite = teacher.get_by_label("Адрес доски").input_value()
        teacher.get_by_role("button", name="Закрыть").click()
        guest.goto(invite)
        saved(guest)
        expect(guest.get_by_role("button", name="Жесты", exact=True)).to_have_attribute("aria-pressed", "false")
        board = urlparse(guest.url).path.split("/")[-1]

        teacher.get_by_role("button", name="Синий", exact=True).click()
        teacher.get_by_label("Толщина пера").select_option("8")
        draw(teacher, (380, 240), (510, 240), release=False)
        pixel(guest, (460, 240), "#275fe5")
        teacher.mouse.move(*canvas_point(teacher, 570, 240), steps=3)
        pixel(guest, (550, 240), "#275fe5")
        assert any(frame["type"] == "preview" and "offset" in frame["data"] for frame in sent)
        assert any(frame["type"] == "state" and frame["preview"]["append"] for frame in received)
        assert state(guest, board)["objects"] == []
        teacher.mouse.up()
        saved(teacher)
        teacher.reload()
        saved(teacher)
        pixel(teacher, (460, 240), "#275fe5")

        guest.get_by_role("button", name="Текст", exact=True).click()
        guest.mouse.click(*canvas_point(guest, 380, 350))
        guest.get_by_label("Текст на доске").fill("Решение x² = 4\nx = ±2")
        guest.get_by_role("button", name="Сохранить", exact=True).click()
        saved(guest)
        teacher.get_by_role("button", name="Отмена", exact=True).click()
        pixel(guest, (460, 240), "#275fe5", present=False)
        assert [obj["value"]["text"] for obj in state(guest, board)["objects"]] == ["Решение x² = 4\nx = ±2"]

        teacher.get_by_role("button", name="Красный").click()
        draw(teacher, (600, 300), (710, 300))
        saved(teacher)

        teacher.get_by_role("button", name="Выбор", exact=True).click()
        draw(teacher, (310, 255), (755, 455))
        expect(teacher.locator("#copy-selection")).to_be_enabled()
        teacher.keyboard.press("ControlOrMeta+c")
        expect(teacher.locator("#paste-selection")).to_be_enabled()
        teacher.keyboard.press("ControlOrMeta+v")
        expect(teacher.locator("#paste-selection")).to_have_attribute("aria-pressed", "true")
        teacher.mouse.click(*canvas_point(teacher, 600, 460))
        saved(teacher)
        verify(guest, board, lambda result: len(result["objects"]) == 4)
        values = [item["value"] for item in state(teacher, board)["objects"]]
        assert values[0]["text"] == values[2]["text"]
        assert values[1]["color"] == values[3]["color"]
        teacher.get_by_role("button", name="Отмена", exact=True).click()
        saved(teacher)
        verify(guest, board, lambda result: len(result["objects"]) == 2)

        teacher.mouse.click(*canvas_point(teacher, 650, 300))
        teacher.locator("#copy-selection").click()
        teacher.locator("#paste-selection").click()
        teacher.mouse.click(*canvas_point(teacher, 790, 460))
        saved(teacher)
        teacher.reload()
        saved(teacher)
        assert len(state(teacher, board)["objects"]) == 3
        teacher.get_by_role("button", name="Отмена", exact=True).click()
        saved(teacher)
        verify(guest, board, lambda result: len(result["objects"]) == 2)
        teacher.get_by_role("button", name="Перо", exact=True).click()
        guest.wait_for_function("""async () => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("boards").objectStore("boards").getAll();
                r.onsuccess = () => {
                    db.close();
                    resolve(r.result.some((board) => board.objects.some((entry) => entry.value.color === "#c53947")));
                };
            });
        }""")
        pixel(guest, (650, 300), "#c53947")
        guest.get_by_role("button", name="Выбор").click()
        draw(guest, (650, 300), (670, 380))
        pixel(teacher, (670, 380), "#c53947")
        teacher.get_by_role("button", name="Отмена", exact=True).click()
        expect(teacher.locator("#board-notice")).to_contain_text("объект уже изменился")
        pixel(teacher, (670, 380), "#c53947")
        guest.get_by_role("button", name="Удалить").click()
        pixel(teacher, (670, 380), "#c53947", present=False)
        guest.get_by_role("button", name="Отмена", exact=True).click()
        pixel(teacher, (670, 380), "#c53947")

        teacher.get_by_role("button", name="Зелёный").click()
        for zoom, label, y in (("Увеличить масштаб", "200%", 480), ("Уменьшить масштаб", "50%", 520)):
            teacher.locator("#zoom-reset").click()
            teacher.get_by_role("button", name=zoom).click(click_count=2)
            expect(teacher.locator("#zoom-reset")).to_have_text(label)
            expect(guest.locator("#zoom-reset")).to_have_text("100%")
            draw(teacher, (560, y), (640, y))
            pixel(teacher, (600, y), "#14795c")
            saved(teacher)
        teacher.locator("#zoom-reset").click()

        teacher.get_by_role("button", name="Рука").click()
        draw(teacher, (550, 170), (550, 230))
        pixel(teacher, (670, 440), "#c53947")
        teacher.get_by_role("button", name="Перо").click()
        draw_with_stylus(teacher_context.new_cdp_session(teacher), teacher, (350, 570), (420, 570))
        pixel(teacher, (400, 570), "#14795c")
        saved(teacher)

        guest.wait_for_function("() => Boolean(navigator.serviceWorker.controller)")
        guest_context.set_offline(True)
        expect(guest.locator("#status")).to_have_text("Нет связи")
        guest.get_by_role("button", name="Перо").click()
        guest.get_by_role("button", name="Синий", exact=True).click()
        draw(guest, (470, 560), (540, 560))
        pixel(guest, (500, 560), "#275fe5")
        guest.wait_for_function("""async () => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 2);
                r.onsuccess = () => resolve(r.result);
            });
            return new Promise((resolve) => {
                const r = db.transaction("queue").objectStore("queue").count();
                r.onsuccess = () => { db.close(); resolve(r.result === 1); };
            });
        }""")
        draw(teacher, (730, 570), (820, 570))
        saved(teacher)
        guest.reload(wait_until="domcontentloaded")
        expect(guest.locator("#status")).to_have_text("Офлайн · 1", timeout=10000)
        pixel(guest, (500, 560), "#275fe5")
        guest_context.set_offline(False)
        saved(guest)
        pixel(teacher, (500, 620), "#275fe5")
        pixel(guest, (775, 510), "#14795c")
        verify(teacher, board, lambda data: sum(obj["value"]["color"] == "#275fe5" for obj in data["objects"]) == 1)

        teacher.get_by_role("button", name="Ссылка ученику").click()
        teacher.get_by_role("button", name="Заменить ссылку").click()
        teacher.get_by_role("button", name="Отключить старую ссылку").click()
        expect(teacher.locator("#invite-feedback")).to_have_text("Ссылка заменена.")
        expect(guest.locator("#entrance-title")).to_have_text("Доска недоступна")
        new_invite = teacher.get_by_label("Адрес доски").input_value()
        assert new_invite != invite
        guest.goto(new_invite)
        saved(guest)
        pixel(guest, (500, 560), "#275fe5")
        assert not errors, errors
        check_navigation_gestures(browser, url)
        check_offline_undo_redo_follow_up(browser, url)
        check_stylus_sync_resilience(browser, url)
        check_ws_delta_reconnect(browser, url)
        check_image_pinning(browser, url)
        check_guest_links_and_revocation(browser, url)
        check_pdf_import_and_exports(browser, url)
        print("Chrome passed: live stroke, persistence, independent undo/zoom, move/delete, mouse/touch gestures, pen events, offline reload, reconnection, offline undo/redo edits, stylus sync resilience, delta WS reconnect, image pinning, link rotation, lesson/view guest links, student-change revocation, pdf import & exports")
        browser.close()


if __name__ == "__main__":
    main()
