import os
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

from tests.test_desk import PASSWORD, serve


def canvas_point(page, x, y):
    box = page.locator("#canvas").bounding_box()
    return box["x"] + x, box["y"] + y


def draw(page, start, end, release=True):
    page.mouse.move(*canvas_point(page, *start))
    page.mouse.down()
    page.mouse.move(*canvas_point(page, *end), steps=8)
    if release:
        page.mouse.up()


def pixel(page, point, hex_color, present=True):
    rgb = [int(hex_color[i:i + 2], 16) for i in (1, 3, 5)]
    page.wait_for_function(
        """([x,y,rgb,present]) => {
            const canvas = document.getElementById("canvas");
            if (!canvas.clientWidth || !canvas.width) return false;
            const scale = canvas.width / canvas.clientWidth;
            const data = canvas.getContext("2d").getImageData(Math.round(x*scale), Math.round(y*scale), 1, 1).data;
            const match = data[3] > 170 && rgb.every((part,i) => Math.abs(part - data[i]) < 12);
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


def main():
    with tempfile.TemporaryDirectory() as temporary, serve(Path(temporary) / "desk.sqlite3", PASSWORD) as url, sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("DESK_TEST_CHANNEL") or None)
        teacher_context = browser.new_context(viewport={"width": 1200, "height": 780})
        guest_context = browser.new_context(viewport={"width": 1100, "height": 760})
        teacher = teacher_context.new_page()
        guest = guest_context.new_page()
        errors = []
        teacher.on("pageerror", lambda error: errors.append(str(error)))
        guest.on("pageerror", lambda error: errors.append(str(error)))

        teacher.goto(url)
        teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher.get_by_role("button", name="Войти").click()
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название").fill("Алгебра")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        saved(teacher)
        teacher.get_by_role("button", name="Переименовать доску").click()
        teacher.get_by_label("Название").fill("Алгебра · уравнения")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        expect(teacher.locator("#board-title")).to_have_text("Алгебра · уравнения")
        teacher.get_by_role("button", name="Ссылка ученику").click()
        invite = teacher.get_by_label("Адрес доски").input_value()
        teacher.get_by_role("button", name="Закрыть").click()
        guest.goto(invite)
        saved(guest)
        board = urlparse(guest.url).path.split("/")[-1]

        teacher.get_by_role("button", name="Синий", exact=True).click()
        teacher.get_by_label("Толщина пера").select_option("8")
        draw(teacher, (380, 240), (510, 240), release=False)
        pixel(guest, (460, 240), "#275fe5")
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
        guest.wait_for_function("""async () => {
            const db = await new Promise((resolve) => {
                const r = indexedDB.open("online-desk", 1);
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
        start = canvas_point(teacher, 350, 570)
        end = canvas_point(teacher, 420, 570)
        cdp = teacher_context.new_cdp_session(teacher)
        for event, point, button, buttons in (
            ("mousePressed", start, "left", 1), ("mouseMoved", end, "none", 1), ("mouseReleased", end, "left", 0),
        ):
            cdp.send("Input.dispatchMouseEvent", {
                "type": event, "x": point[0], "y": point[1], "button": button, "buttons": buttons,
                "clickCount": 1, "pointerType": "pen",
            })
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
                const r = indexedDB.open("online-desk", 1);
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
        expect(guest.locator("#status")).to_have_text("Нет связи", timeout=10000)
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
        print("Chrome passed: live stroke, persistence, independent undo/zoom, move/delete, pen events, offline reload, reconnection, link rotation")
        browser.close()


if __name__ == "__main__":
    main()
