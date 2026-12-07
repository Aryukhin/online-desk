import os
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from tests.asgi_server import serve
from tests.test_desk import PASSWORD


def main():
    messages = []
    with tempfile.TemporaryDirectory() as temporary, serve(
        Path(temporary) / "desk.sqlite3", PASSWORD, lambda *message: messages.append(message),
    ) as url, sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("DESK_TEST_CHANNEL") or None)
        teacher = browser.new_page(viewport={"width": 1200, "height": 780})
        student = browser.new_page(viewport={"width": 390, "height": 820}, has_touch=True, is_mobile=True)
        guest = browser.new_context().new_page()
        errors = []
        live_http = []
        for page in (teacher, student, guest):
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: live_http.append(request.method)
                    if request.url.split("?")[0].endswith(("/sync", "/preview", "/presence", "/operation")) else None)

        teacher.goto(url)
        teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher.get_by_role("button", name="Войти").click()
        teacher.get_by_role("link", name="Ученики").click()
        teacher.get_by_role("button", name="Добавить ученика").click()
        teacher.get_by_label("Имя ученика").fill("Анна")
        teacher.get_by_label("Логин", exact=True).fill("anna")
        teacher.get_by_role("button", name="Добавить", exact=True).click()
        teacher.get_by_role("button", name="Выдать ссылку").click()
        expect(teacher.get_by_label("Одноразовая ссылка")).to_be_visible()
        enrollment = teacher.get_by_label("Одноразовая ссылка").input_value()
        teacher.get_by_role("button", name="Закрыть", exact=True).click()
        teacher.get_by_role("link", name="Мои доски").click()
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название").fill("Прошлый урок")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        teacher.get_by_role("button", name="Ученик", exact=True).click()
        teacher.get_by_label("Выберите ученика").select_option(label="Анна (anna)")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()

        teacher.get_by_role("button", name="Заметки", exact=True).click()
        teacher.get_by_label("Что повторить, где остановились").fill("Повторить дроби")
        teacher.get_by_role("button", name="Сохранить заметку").click()
        teacher.locator("#back").click()
        teacher.get_by_role("button", name="Заметки к доске Прошлый урок").click()
        expect(teacher.get_by_label("Что повторить, где остановились")).to_have_value("Повторить дроби")
        teacher.get_by_role("button", name="Закрыть", exact=True).click()
        teacher.get_by_role("link", name="Прошлый урок").click()

        teacher.get_by_role("button", name="Домашнее задание", exact=True).click()
        teacher.get_by_role("button", name="Новое задание").click()
        teacher.get_by_label("Что сделать").fill("Упражнение 7")
        due = (datetime.now() + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M")
        teacher.get_by_label("Срок сдачи по местному времени").fill(due)
        teacher.get_by_role("button", name="Сохранить задание").click()
        expect(teacher.locator("#homework-list")).to_contain_text("Упражнение 7")
        teacher.get_by_role("button", name="Закрыть", exact=True).click()

        student.goto(enrollment)
        student.get_by_label("Новый пароль").fill(PASSWORD)
        student.get_by_label("Повторите пароль").fill(PASSWORD)
        student.get_by_role("button", name="Активировать аккаунт").click()
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        assert student.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(student.locator("#portal-homework")).to_contain_text("Упражнение 7")
        student.get_by_label("Канал напоминаний").select_option("sms")
        student.get_by_label("Номер телефона с кодом страны").fill("+79991234567")
        student.get_by_role("button", name="Получить код").click()
        expect(student.get_by_label("Код из сообщения")).to_be_visible()
        code = messages[-1][1].split()[-1]
        student.get_by_label("Код из сообщения").fill(code)
        student.get_by_role("button", name="Подтвердить номер").click()
        expect(student.locator("#phone-status")).to_have_text("Подтверждён +79991234567")

        student.locator("#portal-boards").get_by_role("link", name="Прошлый урок").click()
        expect(student.locator("#status")).to_have_text("Сохранено")
        expect(student.locator("#board-notes")).to_be_hidden()
        expect(teacher.locator("#participants")).to_have_text("2 участника")
        expect(student.locator("#share")).to_be_hidden()
        student.get_by_role("button", name="Домашнее задание").click()
        expect(student.locator("#homework-list")).to_contain_text("Упражнение 7")
        expect(student.locator("#homework-new")).to_be_hidden()
        student.get_by_role("button", name="Закрыть", exact=True).click()

        teacher.get_by_role("button", name="Ссылка ученику").click()
        invite = teacher.get_by_label("Адрес доски").input_value()
        teacher.get_by_role("button", name="Закрыть", exact=True).click()
        guest.goto(invite)
        expect(guest.locator("#status")).to_have_text("Сохранено")
        expect(guest.locator("#board-notes")).to_be_hidden()
        expect(guest.locator("#board-homework")).to_be_hidden()
        expect(teacher.locator("#participants")).to_have_text("3 участника")
        second_tab = guest.context.new_page()
        second_tab.goto(invite)
        expect(teacher.locator("#participants")).to_have_text("4 участника")
        second_tab.close(run_before_unload=True)
        expect(teacher.locator("#participants")).to_have_text("3 участника", timeout=3500)

        teacher.get_by_role("button", name="Ученик", exact=True).click()
        teacher.get_by_label("Выберите ученика").select_option("")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        expect(student.locator("#entrance-note")).to_have_text("Эта доска недоступна вашему аккаунту.")
        expect(guest.locator("#status")).to_have_text("Сохранено")
        student.goto(url + "/student")
        student.get_by_role("button", name="Выйти").click()
        student.get_by_label("Логин ученика").fill("anna")
        student.get_by_label("Пароль ученика").fill(PASSWORD)
        student.get_by_role("button", name="Войти").click()
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        teacher.get_by_role("button", name="Ученик", exact=True).click()
        teacher.get_by_label("Выберите ученика").select_option(label="Анна (anna)")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        teacher.get_by_role("button", name="Ученик", exact=True).click()
        teacher.get_by_role("button", name="Карточка ученика", exact=True).click()
        teacher.get_by_label("Предмет", exact=True).fill("Алгебра")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        teacher.get_by_role("button", name="Занятия", exact=True).click()
        teacher.get_by_label("Тема нового занятия").fill("Линейные уравнения")
        teacher.get_by_role("button", name="Создать занятие").click()
        expect(teacher.locator("#board-title")).to_have_text("Линейные уравнения")
        teacher.get_by_role("button", name="Домашнее задание", exact=True).click()
        teacher.get_by_role("button", name="Новое задание").click()
        teacher.get_by_label("Что сделать").fill("Решить уравнение")
        teacher.get_by_label("Срок сдачи по местному времени").fill(due)
        teacher.get_by_role("button", name="Сохранить задание").click()
        expect(teacher.locator("#homework-list")).to_contain_text("Решить уравнение")
        student.reload()
        student.locator("#portal-homework").get_by_role("link", name="Линейные уравнения").click()
        expect(student.locator("#board-title")).to_have_text("Линейные уравнения")
        student.get_by_role("button", name="Домашнее задание", exact=True).click()
        expect(student.locator("#homework-list")).to_contain_text("Решить уравнение")
        assert not errors, errors
        assert not live_http, live_http
        print("Chrome passed: roster, enrollment, portal, homework, phone verification, private notes and guest compatibility")
        browser.close()


if __name__ == "__main__":
    main()
