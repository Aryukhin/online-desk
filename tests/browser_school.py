import os
import tempfile
from base64 import b64encode
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from tests.asgi_server import serve
from tests.test_desk import PASSWORD


STUDENT_PASSWORD = "Passw0rd"


def homework_photo(size, image_format, *, orientation=None):
    data = BytesIO()
    with Image.new("RGB", size, "white") as image:
        options = {}
        if orientation is not None:
            exif = image.getexif()
            exif[274] = orientation
            options["exif"] = exif
        image.save(data, image_format, **options)
    return data.getvalue()



def synthetic_pdf(title="test"):
    data = BytesIO()
    with Image.new("RGB", (8, 8), "white") as image:
        image.save(data, format="PDF", title=title)
    return data.getvalue()


def main():
    messages = []
    with tempfile.TemporaryDirectory() as temporary, serve(
        Path(temporary) / "desk.sqlite3", PASSWORD, lambda *message: messages.append(message),
    ) as url, sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("DESK_TEST_CHANNEL") or None)
        teacher = browser.new_context(viewport={"width": 1200, "height": 780}).new_page()
        student = browser.new_page(viewport={"width": 390, "height": 820}, has_touch=True, is_mobile=True)
        guest = browser.new_context().new_page()
        errors = []
        live_http = []
        for page in (teacher, student, guest):
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda request: live_http.append(request.method)
                    if request.url.split("?")[0].endswith(("/sync", "/preview", "/presence", "/operation")) else None)

        student.goto(url)
        expect(student.get_by_role("heading", name="Кабинет ученика")).to_be_visible()
        expect(student.locator("#student-login").get_by_label("Логин ученика")).to_be_visible()
        expect(student.get_by_label("Пароль преподавателя")).to_be_hidden()
        expect(student.get_by_role("link", name="Вход для преподавателя")).to_have_count(0)

        teacher.goto(url + "/teacher")
        expect(teacher.get_by_role("heading", name="Кабинет преподавателя")).to_be_visible()
        expect(teacher.locator("#student-login").get_by_label("Логин ученика")).to_be_hidden()
        teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher.get_by_role("button", name="Войти").click()
        expect(teacher.get_by_role("heading", name="Сегодня")).to_be_visible()
        for width in (390, 768, 1280):
            teacher.set_viewport_size({"width": width, "height": 850})
            assert teacher.evaluate("document.documentElement.scrollWidth <= innerWidth")
        teacher.get_by_role("link", name="Ученики").click()
        public_home = teacher.context.new_page()
        public_home.goto(url)
        expect(public_home.get_by_role("heading", name="Кабинет ученика")).to_be_visible()
        expect(public_home.get_by_label("Пароль преподавателя")).to_be_hidden()
        public_home.close()
        teacher.get_by_role("button", name="Добавить ученика").click()
        teacher.get_by_label("Имя ученика").fill("Анна")
        teacher.get_by_label("Логин", exact=True).fill("anna")
        teacher.get_by_role("button", name="Добавить", exact=True).click()
        teacher.get_by_role("button", name="Выдать ссылку").click()
        expect(teacher.get_by_label("Одноразовая ссылка")).to_be_visible()
        enrollment = teacher.get_by_label("Одноразовая ссылка").input_value()
        teacher.get_by_role("button", name="Закрыть", exact=True).click()
        teacher.get_by_role("button", name="Карточка", exact=True).click()
        teacher.locator('[data-profile-tab="plan"]').click()
        for title in ("Дроби", "Уравнения"):
            teacher.get_by_role("button", name="Добавить тему").click()
            teacher.locator("#topic-title").fill(title)
            teacher.locator("#topic-description").fill("Практика")
            teacher.locator("#topic-save").click()
            expect(teacher.locator("#topic-dialog")).to_be_hidden()
        teacher.locator(".plan-topic").first.click()
        teacher.locator("#topic-position").select_option(label="2")
        teacher.locator("#topic-status").select_option("done")
        teacher.locator("#topic-save").click()
        expect(teacher.locator(".plan-count")).to_have_text("Пройдено 1 из 2")
        expect(teacher.locator(".plan-title").first).to_have_text("Уравнения")
        expect(teacher.locator(".plan-step.current")).to_contain_text("Уравнения")
        teacher.locator(".plan-topic").last.click()
        teacher.locator("#topic-remove").click()
        teacher.locator("#topic-close").click()
        expect(teacher.locator(".plan-step")).to_have_count(2)
        teacher.locator(".plan-topic").last.click()
        teacher.locator("#topic-remove").click()
        teacher.locator("#topic-save").click()
        expect(teacher.locator(".plan-step")).to_have_count(1)
        teacher.locator("#profile-details-close").click()
        teacher.get_by_role("link", name="Мои доски").click()
        teacher.get_by_role("button", name="Новая доска").click()
        teacher.get_by_label("Название", exact=True).fill("Прошлый урок")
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
        teacher.get_by_role("button", name="Сохранить и прикрепить файлы").click()
        expect(teacher.locator("#homework-file-picker")).to_be_enabled()
        expect(teacher.locator("#homework-file-picker")).to_be_visible()
        teacher.locator("#homework-file-picker").set_input_files({
            "name": "Условия.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("hw-conditions"),
        })
        expect(teacher.locator("#homework-materials")).to_contain_text("Условия.pdf")
        teacher.locator("#homework-files-close").click()
        teacher.get_by_role("button", name="Закрыть", exact=True).click()

        homework_board = teacher.url
        teacher.goto(url + "/teacher?section=homework")
        teacher.get_by_role("button", name="Новое задание").click()
        expect(teacher.locator("#homework-target-student option:checked")).to_have_text("Анна (anna)")
        expect(teacher.locator("#homework-target-board option:checked")).to_have_text("Прошлый урок")
        teacher.get_by_label("Срок сдачи по местному времени").fill(
            (datetime.now() + timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M"))
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        expect(teacher.locator("#homework-error")).to_have_text("Добавьте описание или прикрепите файл.")
        teacher.locator("#homework-initial-file").set_input_files({
            "name": "Многостраничное задание.pdf", "mimeType": "application/pdf",
            "buffer": (Path(__file__).resolve().parents[1] / "desk/learning/plan.pdf").read_bytes(),
        })
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        expect(teacher.locator("#teacher-homework-list")).to_contain_text("Многостраничное задание.pdf")
        expect(teacher.locator("#teacher-homework-status")).to_have_text("Задание сохранено.")
        expect(teacher.locator("#homework-dialog")).to_be_hidden()
        expect(teacher).to_have_url(url + "/teacher?section=homework")

        student.goto(enrollment.split("#")[0])
        expect(student.locator("#entrance-title")).to_have_text("Ссылка неполная")
        student.goto(enrollment)
        student.get_by_label("Новый пароль").fill("Passw0r")
        student.get_by_role("button", name="Сохранить пароль").click()
        expect(student.locator("#login-error")).to_contain_text("не менее 8")
        student.locator('[aria-controls="student-new-password"]').press("Space")
        expect(student.get_by_label("Новый пароль")).to_have_attribute("type", "text")
        student.locator('[aria-controls="student-new-password"]').press("Space")
        expect(student.get_by_label("Новый пароль")).to_have_attribute("type", "password")
        student.get_by_label("Новый пароль").fill(STUDENT_PASSWORD)
        student.get_by_role("button", name="Сохранить пароль").click()
        expect(student.locator("#login-error")).to_have_text("Пароли не совпадают.")
        student.get_by_label("Повторите пароль").fill(STUDENT_PASSWORD)
        student.get_by_role("button", name="Сохранить пароль").click()
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        student.goto(url)
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        expect(student.get_by_label("Пароль преподавателя")).to_be_hidden()
        assert student.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(student.locator("#portal-homework")).to_contain_text("Упражнение 7")
        student.locator("#portal-homework article").filter(has_text="Упражнение 7").get_by_role(
            "button", name="Открыть задание",
        ).click()
        expect(student.locator("#homework-materials")).to_contain_text("Условия.pdf")
        expect(student.locator("#homework-file-picker")).to_be_visible()
        student.locator("#homework-file-picker").set_input_files({
            "name": "Решение.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("hw-solution"),
        })
        expect(student.locator("#homework-response-files")).to_contain_text("Решение.pdf")
        image = homework_photo((64, 180), "PNG")
        rotated = homework_photo((80, 160), "JPEG", orientation=6)
        with student.expect_file_chooser() as photo:
            student.get_by_role("button", name="Добавить фото").tap()
        photo.value.set_files([
            {"name": "Фото решения.png", "mimeType": "image/png", "buffer": image},
            {"name": "Вторая страница.jpg", "mimeType": "image/jpeg", "buffer": rotated},
            *[
                {"name": f"Фото {number}.png", "mimeType": "image/png", "buffer": image}
                for number in range(3, 7)
            ],
        ])
        expect(student.locator("#homework-response-files")).to_contain_text("Фото 6.png")
        expect(student.get_by_role("button", name="Добавить фото")).to_be_enabled()
        student.locator("#homework-file-picker").set_input_files({
            "name": "Фото 7.png", "mimeType": "image/png", "buffer": image,
        })
        expect(student.locator("#homework-response-files")).to_contain_text("Фото 7.png")
        expect(student.locator("#homework-response-files")).to_contain_text("Фото решения.png")
        expect(student.locator("#homework-response-files")).to_contain_text("Вторая страница.jpg")
        expect(student.locator("#homework-response-export").get_by_role(
            "button", name="Скачать фото одним PDF",
        )).to_be_visible()
        student.get_by_role("button", name="Сдать работу").click()
        expect(student.locator("#homework-attempts")).to_contain_text("На проверке")
        student.locator("#homework-files-close").click()
        expect(student.locator("#portal-homework")).to_contain_text("На проверке")
        pdf_name = "Многостраничное задание.pdf"
        student.get_by_role("link", name="Домашние задания", exact=True).click()
        pdf_row = student.locator("#portal-homework article").filter(has_text=pdf_name)
        pdf_row.get_by_role("button", name="Открыть задание").click()
        student.get_by_role("button", name="Открыть PDF " + pdf_name).click()
        expect(student.locator("#homework-pdf-page")).to_have_text("Страница 1 из 7", timeout=15000)
        expect(student.locator("#homework-pdf-viewport canvas")).to_be_visible()
        student.get_by_role("button", name="Следующая страница").click()
        expect(student.locator("#homework-pdf-page")).to_have_text("Страница 2 из 7")
        student.get_by_role("button", name="Предыдущая страница").click()
        expect(student.locator("#homework-pdf-page")).to_have_text("Страница 1 из 7")
        with student.expect_download() as download:
            student.locator("#homework-pdf-download").click()
        assert download.value.suggested_filename == pdf_name
        student.get_by_role("button", name="К заданию").click()
        expect(student.locator("#homework-files-dialog")).to_be_visible()
        student.locator("#homework-files-close").click()
        teacher.goto(url + "/teacher?section=homework")
        reviewed = teacher.locator("#teacher-homework-list article").filter(has_text="Упражнение 7")
        reviewed.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-attempts")).to_contain_text("Фото решения.png")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Вторая страница.jpg")
        with teacher.expect_download() as pdf_download:
            teacher.locator("#homework-attempts").get_by_role("button", name="Скачать фото одним PDF").click()
        assert pdf_download.value.suggested_filename.endswith(".pdf")
        pdf_contents = b64encode(pdf_download.value.path().read_bytes()).decode()
        pages = teacher.evaluate("""async (encoded) => {
            const library = await import("/pdfjs-6.5.438/pdf.min.mjs");
            library.GlobalWorkerOptions.workerSrc = "/pdfjs-6.5.438/pdf.worker.min.mjs";
            const data = Uint8Array.from(atob(encoded), char => char.charCodeAt(0));
            const task = library.getDocument({ data, useWasm: false });
            try {
                const pdf = await task.promise;
                const layout = [];
                for (let number = 1; number <= pdf.numPages; number++) {
                    const page = await pdf.getPage(number);
                    const {width, height} = page.getViewport({scale: 1});
                    layout.push(width > height ? "landscape" : "portrait");
                    page.cleanup();
                }
                return layout;
            } finally {
                await task.destroy();
            }
        }""", pdf_contents)
        assert pages == ["portrait", "landscape", *["portrait"] * 5], pages
        with teacher.expect_download() as photo_download:
            teacher.get_by_role("link", name="Скачать Фото решения.png", exact=True).click()
        assert photo_download.value.path().read_bytes() == image
        teacher.locator("#homework-files-close").click()
        row = teacher.locator("#teacher-homework-list article").filter(has_text=pdf_name)
        teacher.once("dialog", lambda dialog: dialog.dismiss())
        row.get_by_role("button", name="Удалить").click()
        expect(row).to_be_visible()
        teacher.once("dialog", lambda dialog: dialog.accept())
        row.get_by_role("button", name="Удалить").click()
        expect(row).to_have_count(0)
        student.reload()
        expect(student.locator("#portal-homework")).to_contain_text("Упражнение 7")
        expect(pdf_row).to_have_count(0)
        teacher.goto(homework_board)
        expect(teacher.locator("#status")).to_have_text("Сохранено")

        expect(student.locator("#student-profile")).to_be_hidden()
        student.get_by_role("link", name="План", exact=True).tap()
        expect(student.locator(".plan-topic")).to_be_visible()
        student.reload()
        expect(student.locator(".plan-topic")).to_have_count(1)
        expect(student.locator(".plan-topic")).to_contain_text("Уравнения")
        expect(student.locator(".plan-add")).to_have_count(0)
        student.emulate_media(reduced_motion="reduce")
        assert student.locator(".plan-disk").evaluate("el => getComputedStyle(el, '::before').animationName") == "none"
        assert student.evaluate("document.documentElement.scrollWidth <= innerWidth")
        student.locator(".plan-topic").tap()
        expect(student.locator("#topic-detail")).to_have_text("Практика")
        expect(student.locator("#topic-save")).to_be_hidden()
        student.locator("#topic-close").tap()
        student.get_by_role("link", name="Домашние задания", exact=True).click()
        student.get_by_label("Тема, описание или файл").fill("упражнение")
        student.get_by_role("button", name="Применить").click()
        expect(student.locator("#portal-homework")).to_contain_text("Упражнение 7")
        student.get_by_role("link", name="Профиль").click()
        student.get_by_label("Канал напоминаний").select_option("sms")
        student.get_by_label("Номер телефона с кодом страны").fill("+79991234567")
        student.get_by_role("button", name="Получить код").click()
        expect(student.get_by_label("Код из сообщения")).to_be_visible()
        code = messages[-1][1].split()[-1]
        student.get_by_label("Код из сообщения").fill(code)
        student.get_by_role("button", name="Подтвердить номер").click()
        expect(student.locator("#phone-status")).to_have_text("Подтверждён +79991234567")

        student.get_by_role("link", name="Занятия", exact=True).click()
        student.locator("#portal-boards").get_by_role("link", name="Прошлый урок").click()
        expect(student.locator("#status")).to_have_text("Сохранено")
        expect(student.locator("#board-notes")).to_be_hidden()
        expect(teacher.locator("#participants")).to_have_text("2 участника")
        expect(student.locator("#share")).to_be_hidden()
        student.goto(teacher.url)
        expect(student.locator("#status")).to_have_text("Сохранено")
        assert "/student/board/" in student.url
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
        student.goto(url)
        student.get_by_role("button", name="Выйти").click()
        student.locator("#student-login").get_by_label("Логин ученика").fill("anna")
        student.get_by_label("Пароль ученика").fill(STUDENT_PASSWORD)
        student.get_by_role("button", name="Войти").click()
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        teacher.get_by_role("button", name="Ученик", exact=True).click()
        teacher.get_by_label("Выберите ученика").select_option(label="Анна (anna)")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        teacher.get_by_role("button", name="Ученик", exact=True).click()
        teacher.get_by_role("button", name="Карточка ученика", exact=True).click()
        teacher.get_by_label("Предмет", exact=True).fill("Алгебра")
        teacher.get_by_role("button", name="Сохранить", exact=True).click()
        teacher.locator("#board-lessons").click()
        teacher.get_by_label("Тема нового занятия").fill("Линейные уравнения")
        teacher.get_by_role("button", name="Создать занятие").click()
        expect(teacher.locator("#board-title")).to_have_text("Линейные уравнения")
        lesson_id = teacher.url.split("?")[0].rsplit("/",1)[-1]
        teacher.goto(url + "/teacher?section=homework")
        teacher.get_by_role("button", name="Новое задание").click()
        expect(teacher.locator("#homework-target-lesson")).to_be_enabled()
        teacher.locator("#homework-target-lesson").select_option(lesson_id)
        teacher.get_by_label("Что сделать").fill("Решить уравнение")
        teacher.get_by_label("Срок сдачи по местному времени").fill(due)
        teacher.get_by_role("button", name="Сохранить задание").click()
        expect(teacher.locator("#teacher-homework-list")).to_contain_text("Решить уравнение")
        student.reload()
        student.locator("#portal-homework").get_by_role("link", name="Линейные уравнения").click()
        expect(student.locator("#board-title")).to_have_text("Линейные уравнения")
        student.get_by_role("button", name="Домашнее задание", exact=True).click()
        expect(student.locator("#homework-list")).to_contain_text("Решить уравнение")
        teacher.goto(url + "/students")
        student.goto(url + "/student")
        student.get_by_role("button", name="Выйти").click()
        student.get_by_role("button", name="Забыли пароль?").click()
        student.locator("#student-recovery").get_by_label("Логин ученика").fill("anna")
        student.get_by_role("button", name="Запросить сброс").click()
        expect(student.locator("#entrance-title")).to_have_text("Запрос принят")
        teacher.reload()
        teacher.get_by_role("button", name="Подтвердить", exact=True).click()
        expect(teacher.get_by_label("Одноразовая ссылка")).to_be_visible()
        recovery = teacher.get_by_label("Одноразовая ссылка").input_value()
        teacher.get_by_role("button", name="Закрыть", exact=True).click()

        # Use the approved link in a browser with an active teacher cookie.
        shared = teacher.context.new_page()
        shared.on("pageerror", lambda error: errors.append(str(error)))
        shared.goto(recovery)
        shared.get_by_label("Новый пароль").fill("Newpass8")
        shared.get_by_label("Повторите пароль").fill("Newpass8")
        shared.get_by_role("button", name="Сохранить пароль").click()
        expect(shared).to_have_url(url + "/student")
        expect(shared.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        shared.locator("#portal-homework").get_by_role("link", name="Линейные уравнения").click()
        expect(shared.locator("#board-title")).to_have_text("Линейные уравнения")
        student_board = shared.url
        shared.locator("#back").click()
        expect(shared).to_have_url(url + "/student")

        teacher.get_by_role("button", name="Добавить ученика").click()
        teacher.get_by_label("Имя ученика").fill("Борис")
        teacher.get_by_label("Логин", exact=True).fill("boris")
        teacher.get_by_role("button", name="Добавить", exact=True).click()
        teacher.get_by_role("button", name="Выдать ссылку").click()
        expect(teacher.get_by_label("Одноразовая ссылка")).to_be_visible()
        shared.goto(teacher.get_by_label("Одноразовая ссылка").input_value())
        shared.get_by_label("Новый пароль").fill(PASSWORD)
        shared.get_by_label("Повторите пароль").fill(PASSWORD)
        shared.get_by_role("button", name="Сохранить пароль").click()
        expect(shared.get_by_role("heading", name="Борис", exact=True)).to_be_visible()
        shared.goto(student_board)
        expect(shared.locator("#entrance-note")).to_have_text("Эта доска недоступна вашему аккаунту.")
        expect(shared.get_by_label("Пароль преподавателя")).to_be_hidden()
        teacher.reload()
        expect(teacher.get_by_role("heading", name="Ученики")).to_be_visible()

        boris = teacher.locator("#roster-list article").filter(has_text="Борис")
        boris.get_by_role("button", name="Карточка", exact=True).click()
        teacher.once("dialog", lambda dialog: dialog.accept())
        teacher.get_by_role("button", name="Удалить ученика").click()
        expect(teacher.locator("#profile-dialog")).to_be_hidden()
        expect(boris).to_have_count(0)
        shared.goto(url + "/student")
        expect(shared.get_by_label("Пароль ученика")).to_be_visible()

        # Teacher self-study tab («Самообразование») and regression check for «Профиль».
        teacher.set_viewport_size({"width": 1280, "height": 850})
        teacher.get_by_role("link", name="Профиль").click()
        expect(teacher.get_by_role("heading", name="Математика для ML")).to_be_visible()
        expect(teacher.locator("#teacher-plan .plan-topic")).to_have_count(12)

        teacher.get_by_role("link", name="Самообразование").click()
        expect(teacher).to_have_url(url + "/teacher?section=self-study")
        expect(teacher.get_by_role("heading", name="Самообразование")).to_be_visible()
        expect(teacher.locator("#self-study-tracks")).to_contain_text("Пока нет направлений")

        # Create two learning tracks: «Английский» and «Методика преподавания».
        teacher.get_by_role("button", name="Новое направление").click()
        teacher.locator("#self-study-track-title").fill("Английский")
        teacher.locator("#self-study-track-goal").fill("Уровень B2 для чтения статей")
        teacher.locator("#self-study-track-save").click()
        expect(teacher.locator("#self-study-track-dialog")).to_be_hidden()
        expect(teacher.locator("#self-study-route")).to_contain_text("Добавьте первую тему")

        teacher.get_by_role("button", name="Новое направление").click()
        teacher.locator("#self-study-track-title").fill("Методика преподавания")
        teacher.locator("#self-study-track-goal").fill("Интерактивные задания на уроках")
        teacher.locator("#self-study-track-save").click()
        expect(teacher.locator("#self-study-tracks .self-study-track")).to_have_count(2)

        # Select «Английский» and add two topics with separate Конспект, Следующий шаг and deadlines.
        english_card = teacher.locator("#self-study-tracks .self-study-track").filter(has_text="Английский")
        english_card.get_by_role("button", name="Добавить первую тему").click()
        teacher.locator("#self-study-topic-title").fill("Времена глаголов")
        teacher.locator("#self-study-topic-due").fill("2026-12-25")
        teacher.locator("#self-study-topic-description").fill("Повторить Present Perfect")
        teacher.locator("#self-study-topic-notes").fill("Мой подробный конспект по временам")
        teacher.locator("#self-study-topic-next-step").fill("Разобрать 10 предложений")
        teacher.locator("#self-study-topic-save").click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_hidden()

        teacher.locator("#self-study-route .plan-add").click()
        teacher.locator("#self-study-topic-title").fill("Аудирование")
        teacher.locator("#self-study-topic-due").fill("2026-12-20")
        teacher.locator("#self-study-topic-description").fill("Подкасты 15 минут")
        teacher.locator("#self-study-topic-notes").fill("Конспект по аудированию")
        teacher.locator("#self-study-topic-next-step").fill("Послушать выпуск 1")
        teacher.locator("#self-study-topic-save").click()
        expect(teacher.locator("#self-study-route .plan-step")).to_have_count(2)

        # Overview shows completed count, current topic, nearest unfinished deadline (20 дек), and Продолжить.
        expect(english_card).to_contain_text("Пройдено 0 из 2")
        expect(english_card).to_contain_text("Изучаю: Времена глаголов")
        expect(english_card).to_contain_text("20 дек.")

        # Switch to second track, then click «Продолжить» on «Английский» to jump straight to its current topic card.
        methods_card = teacher.locator("#self-study-tracks .self-study-track").filter(has_text="Методика преподавания")
        methods_card.get_by_role("button", name="Открыть маршрут").click()
        english_card.get_by_role("button", name="Продолжить").click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_visible()
        expect(teacher.locator("#self-study-topic-title")).to_have_value("Времена глаголов")
        expect(teacher.locator("#self-study-topic-notes")).to_have_value("Мой подробный конспект по временам")
        expect(teacher.locator("#self-study-topic-next-step")).to_have_value("Разобрать 10 предложений")

        # Attach link and PDF inside the topic card; verify unsafe and malformed URLs are rejected.
        teacher.locator("#self-study-topic-add-link").click()
        teacher.locator("#self-study-topic-link-title").fill("Опасная ссылка")
        teacher.locator("#self-study-topic-link-url").fill("javascript:alert(1)")
        teacher.locator("#self-study-topic-link-form button[type='submit']").click()
        expect(teacher.locator("#self-study-topic-materials-error")).to_be_visible()
        teacher.locator("#self-study-topic-link-url").fill("https://%zz")
        teacher.locator("#self-study-topic-link-form button[type='submit']").click()
        expect(teacher.locator("#self-study-topic-materials-error")).to_be_visible()
        teacher.locator("#self-study-topic-link-title").fill("Грамматика онлайн")
        teacher.locator("#self-study-topic-link-url").fill("https://example.org/grammar")
        teacher.locator("#self-study-topic-link-desc").fill("Примеры с разбором")
        teacher.locator("#self-study-topic-link-form button[type='submit']").click()
        expect(teacher.locator("#self-study-topic-materials")).to_contain_text("Грамматика онлайн")

        study_pdf = synthetic_pdf("self-study-chrome-test")
        teacher.locator("#self-study-topic-add-file").click()
        teacher.locator("#self-study-topic-file-input").set_input_files({
            "name": "Шпаргалка.pdf", "mimeType": "application/pdf", "buffer": study_pdf,
        })
        teacher.locator("#self-study-topic-file-title").fill("Шпаргалка по временам")
        teacher.locator("#self-study-topic-file-desc").fill("Таблица правил")
        teacher.locator("#self-study-topic-file-form button[type='submit']").click()
        expect(teacher.locator("#self-study-topic-materials")).to_contain_text("Шпаргалка по временам")
        with teacher.expect_download() as study_download:
            teacher.locator("#self-study-topic-materials").get_by_role("link", name="Скачать Шпаргалка.pdf").click()
        assert study_download.value.path().read_bytes() == study_pdf
        file_download_href = teacher.locator("#self-study-topic-materials").get_by_role(
            "link", name="Скачать Шпаргалка.pdf",
        ).get_attribute("href")
        assert file_download_href and file_download_href.startswith("/api/teacher/self-study/files/")

        # Reorder current topic to position 2 and mark it «Пройдено» — attachments stay with topic, next becomes «Изучаю».
        teacher.locator("#self-study-topic-position").select_option(label="2")
        teacher.locator("#self-study-topic-status").select_option("done")
        teacher.locator("#self-study-topic-save").click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_hidden()
        expect(teacher.locator("#self-study-route .plan-count")).to_have_text("Пройдено 1 из 2")
        expect(teacher.locator("#self-study-route .plan-title").first).to_have_text("Аудирование")
        expect(teacher.locator("#self-study-route .plan-step.current")).to_contain_text("Аудирование")
        expect(english_card).to_contain_text("Пройдено 1 из 2")
        expect(english_card).to_contain_text("Изучаю: Аудирование")

        # Keyboard navigation on circular route (focus + Enter to open, Escape to close) + reduced motion check.
        first_topic = teacher.locator("#self-study-route .plan-topic").first
        first_topic.focus()
        teacher.keyboard.press("Enter")
        expect(teacher.locator("#self-study-topic-dialog")).to_be_visible()
        expect(teacher.locator("#self-study-topic-title")).to_have_value("Аудирование")
        teacher.keyboard.press("Escape")
        expect(teacher.locator("#self-study-topic-dialog")).to_be_hidden()

        teacher.emulate_media(reduced_motion="reduce")
        assert teacher.locator("#self-study-route .plan-step.current .plan-disk").evaluate(
            "el => getComputedStyle(el, '::before').animationName",
        ) == "none"
        teacher.emulate_media(reduced_motion="no-preference")

        # Edit and then delete the second learning track («Методика преподавания»).
        methods_card = teacher.locator("#self-study-tracks .self-study-track").filter(has_text="Методика преподавания")
        methods_card.get_by_role("button", name="Изменить").click()
        expect(teacher.locator("#self-study-track-dialog")).to_be_visible()
        teacher.locator("#self-study-track-title").fill("Методика и практика")
        teacher.locator("#self-study-track-goal").fill("Практические сценарии уроков")
        teacher.locator("#self-study-track-save").click()
        expect(teacher.locator("#self-study-track-dialog")).to_be_hidden()
        edited_card = teacher.locator("#self-study-tracks .self-study-track").filter(has_text="Методика и практика")
        expect(edited_card).to_contain_text("Практические сценарии уроков")
        teacher.once("dialog", lambda dialog: dialog.accept())
        edited_card.get_by_role("button", name="Удалить").click()
        expect(teacher.locator("#self-study-tracks .self-study-track")).to_have_count(1)
        expect(teacher.locator("#self-study-tracks")).not_to_contain_text("Методика и практика")

        # Add a general library link and file, download the file, then delete both materials and verify 404.
        teacher.locator("#self-study-lib-add-link").click()
        teacher.locator("#self-study-lib-link-title").fill("Словарь терминов")
        teacher.locator("#self-study-lib-link-url").fill("https://example.org/glossary")
        teacher.locator("#self-study-lib-link-desc").fill("Общий справочник")
        teacher.locator("#self-study-lib-link-form button[type='submit']").click()
        expect(teacher.locator("#self-study-materials-list")).to_contain_text("Словарь терминов")

        lib_pdf = synthetic_pdf("self-study-general-library")
        teacher.locator("#self-study-lib-add-file").click()
        teacher.locator("#self-study-lib-file-input").set_input_files({
            "name": "План-чтения.pdf", "mimeType": "application/pdf", "buffer": lib_pdf,
        })
        teacher.locator("#self-study-lib-file-title").fill("Список литературы")
        teacher.locator("#self-study-lib-file-desc").fill("Книги на квартал")
        teacher.locator("#self-study-lib-file-form button[type='submit']").click()
        expect(teacher.locator("#self-study-materials-list")).to_contain_text("Список литературы")
        lib_file_link = teacher.locator("#self-study-materials-list").get_by_role("link", name="Скачать План-чтения.pdf")
        lib_file_href = lib_file_link.get_attribute("href")
        assert lib_file_href and lib_file_href.startswith("/api/teacher/self-study/files/")
        with teacher.expect_download() as lib_download:
            lib_file_link.click()
        assert lib_download.value.path().read_bytes() == lib_pdf

        teacher.locator("#self-study-materials-list").get_by_role(
            "button", name="Удалить материал Список литературы",
        ).click()
        expect(teacher.locator("#self-study-materials-list")).not_to_contain_text("Список литературы")
        deleted_file_status = teacher.evaluate(
            "async (path) => (await fetch(path, { cache: 'no-store' })).status", lib_file_href,
        )
        assert deleted_file_status == 404, deleted_file_status

        teacher.locator("#self-study-materials-list").get_by_role(
            "button", name="Удалить материал Словарь терминов",
        ).click()
        expect(teacher.locator("#self-study-materials-list")).not_to_contain_text("Словарь терминов")

        # Verify a slow topic A upload finishing after switching to topic B does not clobber topic B's form.
        delayed_pdf = synthetic_pdf("self-study-delayed-topic-a")
        release_upload = []

        def hold_once(route):
            release_upload.append(route)

        teacher.route("**/api/teacher/self-study/files", hold_once, times=1)
        teacher.locator("#self-study-route .plan-topic").first.click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_visible()
        teacher.locator("#self-study-topic-add-file").click()
        teacher.locator("#self-study-topic-file-input").set_input_files({
            "name": "Задержанный.pdf", "mimeType": "application/pdf", "buffer": delayed_pdf,
        })
        teacher.locator("#self-study-topic-file-title").fill("Фоновый файл темы A")
        teacher.locator("#self-study-topic-file-form button[type='submit']").click()
        teacher.wait_for_timeout(150)
        assert len(release_upload) == 1
        teacher.locator("#self-study-topic-close").click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_hidden()

        teacher.locator("#self-study-route .plan-topic").last.click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_visible()
        teacher.locator("#self-study-topic-add-file").click()
        expect(teacher.locator("#self-study-topic-file-form")).to_be_visible()
        teacher.locator("#self-study-topic-file-title").fill("Черновик темы B")
        release_upload[0].continue_()
        expect(teacher.locator("#self-study-materials-list")).to_contain_text("Фоновый файл темы A")
        expect(teacher.locator("#self-study-topic-file-form")).to_be_visible()
        expect(teacher.locator("#self-study-topic-file-title")).to_have_value("Черновик темы B")
        teacher.locator("#self-study-topic-close").click()
        expect(teacher.locator("#self-study-topic-dialog")).to_be_hidden()

        # Delete «Времена глаголов» topic and verify its materials return to «Общая библиотека».
        teacher.locator("#self-study-route .plan-topic").last.click()
        teacher.locator("#self-study-topic-remove").click()
        teacher.locator("#self-study-topic-save").click()
        expect(teacher.locator("#self-study-route .plan-step")).to_have_count(1)
        teacher.locator('[data-self-study-filter="general"]').click()
        expect(teacher.locator("#self-study-materials-list")).to_contain_text("Шпаргалка по временам")
        expect(teacher.locator("#self-study-materials-list")).to_contain_text("Грамматика онлайн")

        # Responsive checks: desktop, iPad, phone (no horizontal overflow).
        for width, height in ((1280, 850), (768, 1024), (390, 820)):
            teacher.set_viewport_size({"width": width, "height": height})
            assert teacher.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, height)

        # Logout and verify private self-study state and DOM values are scrubbed on the same page before relogin.
        teacher.get_by_role("button", name="Выйти").click()
        expect(teacher.get_by_label("Пароль преподавателя")).to_be_visible()
        assert teacher.locator("#self-study-tracks").inner_text().strip() == ""
        assert teacher.locator("#self-study-route").inner_text().strip() == ""
        assert teacher.locator("#self-study-materials-list").inner_text().strip() == ""
        assert teacher.locator("#self-study-topic-notes").input_value() == ""
        assert teacher.locator("#self-study-topic-next-step").input_value() == ""
        assert teacher.locator("#self-study-topic-title").input_value() == ""
        teacher_mobile = browser.new_page(viewport={"width": 390, "height": 820}, has_touch=True, is_mobile=True)
        teacher_mobile.on("pageerror", lambda error: errors.append(str(error)))
        teacher_mobile.goto(url + "/teacher?section=self-study")
        teacher_mobile.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher_mobile.get_by_role("button", name="Войти").click()
        expect(teacher_mobile.get_by_role("heading", name="Самообразование")).to_be_visible()
        expect(teacher_mobile.locator("#self-study-tracks")).to_contain_text("Английский")
        expect(teacher_mobile.locator("#self-study-materials-list")).to_contain_text("Шпаргалка по временам")
        assert teacher_mobile.evaluate("document.documentElement.scrollWidth <= innerWidth")
        teacher_mobile.locator("#self-study-route .plan-topic").first.tap()
        expect(teacher_mobile.locator("#self-study-topic-dialog")).to_be_visible()
        expect(teacher_mobile.locator("#self-study-topic-notes")).to_have_value("Конспект по аудированию")
        teacher_mobile.locator("#self-study-topic-close").tap()
        teacher_mobile.close()

        # Verify strict privacy from student, guest, and separate anonymous browsers (including direct file download URL).
        student.goto(url + "/student")
        student.locator("#student-login").get_by_label("Логин ученика").fill("anna")
        student.get_by_label("Пароль ученика").fill("Newpass8")
        student.get_by_role("button", name="Войти").click()
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        expect(student.get_by_role("link", name="Самообразование")).to_have_count(0)

        anonymous_context = browser.new_context()
        anonymous = anonymous_context.new_page()
        anonymous.on("pageerror", lambda error: errors.append(str(error)))
        anonymous.goto(url + "/teacher?section=self-study")
        expect(anonymous.get_by_label("Пароль преподавателя")).to_be_visible()
        expect(anonymous.get_by_role("heading", name="Самообразование")).to_be_hidden()

        for denied_page in (student, guest, anonymous):
            for secret_url in ("/api/teacher/self-study", file_download_href):
                status_code = denied_page.evaluate(
                    "async (path) => (await fetch(path, { cache: 'no-store' })).status", secret_url,
                )
                assert status_code in (401, 403), (secret_url, status_code)
        anonymous_context.close()

        assert not errors, errors
        assert not live_http, live_http
        print("Chrome passed: roster, enrollment, password reset, account switching, portal, homework, phone verification, self-study and guest compatibility")
        browser.close()


if __name__ == "__main__":
    main()
