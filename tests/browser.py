import asyncio
import json
import os
import re
import tempfile
from base64 import b64decode
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

from desk.asgi import LiveBoard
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
        print("Chrome passed: live stroke, persistence, independent undo/zoom, move/delete, mouse/touch gestures, pen events, offline reload, reconnection, offline undo/redo edits, link rotation")
        browser.close()


if __name__ == "__main__":
    main()
