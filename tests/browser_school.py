import os
import sqlite3
import tempfile
import time
from base64 import b64encode
from contextlib import closing
from datetime import datetime, timedelta, timezone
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
        (db_path := Path(temporary) / "desk.sqlite3"), PASSWORD, lambda *message: messages.append(message),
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
        student_task_row = student.locator("#portal-homework article").filter(has_text="Упражнение 7")
        expect(student_task_row.locator(".homework-entry-heading .homework-status-badge")).to_have_text("Назначено")
        student_task_row.get_by_role("button", name="Открыть задание").click()
        expect(student.locator("#homework-card-badges .homework-status-badge")).to_have_text("Назначено")
        expect(student.locator("#homework-status-toggle")).to_be_hidden()
        expect(student.locator("#homework-materials")).to_contain_text("Условия.pdf")
        expect(student.locator("#homework-file-picker")).to_be_visible()
        student.locator("#homework-file-picker").set_input_files({
            "name": "Решение.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("hw-solution"),
        })
        expect(student.locator("#homework-response-files")).to_contain_text("Решение.pdf")
        image = homework_photo((64, 180), "PNG")
        rotated = homework_photo((80, 160), "JPEG", orientation=6)
        long_photo_name = "очень_длинное_неразрывное_имя_фотографии_решения_задания_номер_семь_страница_семь_20261216.png"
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
            "name": long_photo_name, "mimeType": "image/png", "buffer": image,
        })
        expect(student.locator("#homework-response-files")).to_contain_text(long_photo_name)
        expect(student.locator("#homework-response-files")).to_contain_text("Фото решения.png")
        expect(student.locator("#homework-response-files")).to_contain_text("Вторая страница.jpg")
        expect(student.locator("#homework-response-export").get_by_role(
            "button", name="Скачать фото одним PDF",
        )).to_be_visible()
        student.get_by_role("button", name="Сдать работу").click()
        expect(student.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        expect(student.locator("#homework-attempts")).to_contain_text("На проверке")
        expect(student.locator("#homework-status-toggle")).to_be_hidden()
        expected_photo_names = [
            "Фото решения.png", "Вторая страница.jpg",
            *[f"Фото {number}.png" for number in range(3, 7)],
            long_photo_name,
        ]
        student_thumbs = student.locator("#homework-attempts .homework-photo-gallery img")
        expect(student_thumbs).to_have_count(7)
        assert student_thumbs.evaluate_all("imgs => imgs.map(img => img.alt)") == expected_photo_names
        assert student_thumbs.evaluate_all("imgs => imgs.every(img => img.getAttribute('loading') === 'lazy')")
        expect(student.locator("#homework-attempts .homework-attempt-docs")).to_contain_text("Решение.pdf")
        assert student.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert student.locator("#homework-files-dialog").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        student.locator("#homework-attempts .homework-photo-thumb").first.click()
        expect(student.locator("#homework-photo-dialog")).to_be_visible()
        expect(student.locator("#homework-photo-title")).to_have_text("Фото решения.png")
        student.wait_for_function("() => { const img = document.getElementById('homework-photo-full'); return img.complete && img.naturalWidth > 0; }")
        student.locator("#homework-photo-dialog").get_by_role("button", name="К заданию").click()
        expect(student.locator("#homework-photo-dialog")).to_be_hidden()
        student.locator("#homework-files-close").click()
        expect(student_task_row.locator(".homework-entry-heading .homework-status-badge")).to_have_text("На проверке")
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
        expect(reviewed.locator(".homework-entry-heading .homework-status-badge")).to_have_text("На проверке")
        expect(teacher.locator("#teacher-homework-list article").filter(has_text=pdf_name).locator(
            ".homework-entry-heading .homework-status-badge",
        )).to_have_text("Назначено")
        reviewed.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Фото решения.png")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Вторая страница.jpg")
        expect(teacher.locator("#homework-attempts .homework-attempt-docs")).to_contain_text("Решение.pdf")
        teacher_thumbs = teacher.locator("#homework-attempts .homework-photo-gallery img")
        expect(teacher_thumbs).to_have_count(7)
        assert teacher_thumbs.evaluate_all("imgs => imgs.map(img => img.alt)") == expected_photo_names
        assert teacher_thumbs.evaluate_all("imgs => imgs.every(img => img.getAttribute('loading') === 'lazy')")
        expect(teacher.locator("#homework-attempts .homework-photo-bar").get_by_role(
            "button", name="Скачать фото одним PDF",
        )).to_be_visible()

        # Verify no horizontal overflow at desktop, iPad, and phone widths with photo gallery and long filename
        for width in (390, 768, 1280):
            teacher.set_viewport_size({"width": width, "height": 850})
            assert teacher.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert teacher.locator("#homework-files-dialog").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        teacher.set_viewport_size({"width": 1200, "height": 780})

        # Full-size in-app photo preview uses authenticated download URL and preserves gallery order
        teacher.locator("#homework-attempts .homework-photo-thumb").first.click()
        expect(teacher.locator("#homework-photo-dialog")).to_be_visible()
        expect(teacher.locator("#homework-photo-title")).to_have_text("Фото решения.png")
        expect(teacher.locator("#homework-photo-counter")).to_have_text("Фото 1 из 7")
        teacher.wait_for_function("() => { const img = document.getElementById('homework-photo-full'); return img.complete && img.naturalWidth > 0 && img.src.includes('/api/students/homework/'); }")
        teacher.locator("#homework-photo-next").click()
        expect(teacher.locator("#homework-photo-title")).to_have_text("Вторая страница.jpg")
        expect(teacher.locator("#homework-photo-counter")).to_have_text("Фото 2 из 7")
        teacher.locator("#homework-photo-dialog").get_by_role("button", name="К заданию").click()
        expect(teacher.locator("#homework-photo-dialog")).to_be_hidden()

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

        # Teacher changes status directly inside homework card (no board navigation); delayed save waits for confirmation
        teacher.evaluate("""() => {
            const orig = window.fetch.bind(window);
            window.__pendingBadge = null;
            window.fetch = async (...args) => {
                if (typeof args[0] === "string" && args[0].includes("?status")) {
                    await new Promise(resolve => setTimeout(resolve, 150));
                    window.__pendingBadge = document.querySelector("#homework-card-badges .homework-status-badge")?.textContent;
                    window.fetch = orig;
                }
                return orig(...args);
            };
        }""")
        teacher.get_by_role("button", name="Изменить статус").click()
        assert teacher.locator("#homework-status-select option").evaluate_all("opts => opts.map(o => o.value)") == ["returned", "accepted"]
        teacher.locator("#homework-status-select").select_option("accepted")
        teacher.locator("#homework-status-comment").fill("Проверено")
        teacher.get_by_role("button", name="Сохранить статус").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("Принято")
        assert teacher.evaluate("window.__pendingBadge") == "На проверке"
        expect(reviewed.locator(".homework-entry-heading .homework-status-badge")).to_have_text("Принято")
        expect(teacher).to_have_url(url + "/teacher?section=homework")

        # Failed status save shows error and preserves last confirmed status
        teacher.route("**/files?status", lambda route: route.fulfill(
            status=500, content_type="application/json", body='{"error":"Временная ошибка сервера."}',
        ))
        teacher.get_by_role("button", name="Изменить статус").click()
        assert teacher.locator("#homework-status-select option").evaluate_all("opts => opts.map(o => o.value)") == ["submitted", "returned"]
        teacher.locator("#homework-status-select").select_option("submitted")
        teacher.get_by_role("button", name="Сохранить статус").click()
        expect(teacher.locator("#homework-status-error")).to_have_text("Временная ошибка сервера.")
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("Принято")
        expect(reviewed.locator(".homework-entry-heading .homework-status-badge")).to_have_text("Принято")
        teacher.unroute("**/files?status")
        teacher.locator("#homework-files-close").click()

        # Reopen accepted assignment from "done" filter: aborting first cabinet refresh still retries cleanly on close
        teacher.goto(url + "/teacher?section=homework&status=done")
        done_row = teacher.locator("#teacher-homework-list article").filter(has_text="Упражнение 7")
        expect(done_row.locator(".homework-entry-heading .homework-status-badge")).to_have_text("Принято")
        done_row.get_by_role("button", name="Открыть задание").click()
        aborted_once = {"done": False}
        def abort_first_cabinet_get(route):
            if not aborted_once["done"] and route.request.method == "GET":
                aborted_once["done"] = True
                route.abort()
            else:
                route.continue_()
        teacher.route("**/api/students/cabinet?*", abort_first_cabinet_get)
        teacher.get_by_role("button", name="Изменить статус").click()
        teacher.locator("#homework-status-select").select_option("submitted")
        teacher.get_by_role("button", name="Сохранить статус").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        assert aborted_once["done"]
        expect(teacher.locator("#entrance")).to_be_hidden()
        teacher.locator("#homework-files-close").click()
        expect(done_row).to_have_count(0)
        expect(teacher.locator("#entrance")).to_be_hidden()
        teacher.unroute("**/api/students/cabinet?*", abort_first_cabinet_get)

        # Reopened assignment appears in "review" filter; return for revision with feedback and new due date
        teacher.goto(url + "/teacher?section=homework&status=review")
        review_row = teacher.locator("#teacher-homework-list article").filter(has_text="Упражнение 7")
        expect(review_row.locator(".homework-entry-heading .homework-status-badge")).to_have_text("На проверке")
        review_row.get_by_role("button", name="Открыть задание").click()
        teacher.get_by_role("button", name="Изменить статус").click()
        teacher.locator("#homework-status-select").select_option("returned")
        teacher.get_by_role("button", name="Сохранить статус").click()
        expect(teacher.locator("#homework-status-error")).to_have_text("Укажите комментарий для доработки.")
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        teacher.locator("#homework-status-comment").fill("Исправьте знак в ответе")
        revised_due = (datetime.now() + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M")
        teacher.locator("#homework-status-due").fill(revised_due)
        teacher.get_by_role("button", name="Сохранить статус").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На доработке")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Проверено")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Исправьте знак в ответе")
        expect(teacher.locator("#homework-attempts .homework-photo-gallery img")).to_have_count(7)
        expect(review_row).to_have_count(0)
        teacher.locator("#homework-files-close").click()

        # Overdue stays separate from review status in both teacher and student cabinets
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE homework SET due=? WHERE text='Упражнение 7'", (int(time.time()) - 3600,))
        teacher.goto(url + "/teacher?section=homework&status=overdue")
        overdue_row = teacher.locator("#teacher-homework-list article").filter(has_text="Упражнение 7")
        expect(overdue_row.locator(".homework-entry-heading .homework-status-badge")).to_have_text("На доработке")
        expect(overdue_row.locator(".homework-entry-heading .homework-overdue-badge")).to_have_text("Срок прошёл")
        overdue_row.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На доработке")
        expect(teacher.locator("#homework-card-badges .homework-overdue-badge")).to_have_text("Срок прошёл")
        teacher.locator("#homework-files-close").click()

        student.reload()
        student_overdue = student.locator("#portal-homework article").filter(has_text="Упражнение 7")
        expect(student_overdue.locator(".homework-entry-heading .homework-status-badge")).to_have_text("На доработке")
        expect(student_overdue.locator(".homework-entry-heading .homework-overdue-badge")).to_have_text("Срок прошёл")
        student_overdue.get_by_role("button", name="Открыть задание").click()
        expect(student.locator("#homework-card-badges .homework-status-badge")).to_have_text("На доработке")
        expect(student.locator("#homework-card-badges .homework-overdue-badge")).to_have_text("Срок прошёл")
        expect(student.locator("#homework-attempts")).to_contain_text("Исправьте знак в ответе")
        expect(student.locator("#homework-status-toggle")).to_be_hidden()

        # Submit a second attempt with its own photo gallery and long notes to verify multi-gallery + below-fold lazy deferral
        with student.expect_file_chooser() as photo2:
            student.get_by_role("button", name="Добавить фото").tap()
        photo2.value.set_files([
            {"name": "Доработка 1.png", "mimeType": "image/png", "buffer": image},
            {"name": "Доработка 2.jpg", "mimeType": "image/jpeg", "buffer": rotated},
        ])
        expect(student.locator("#homework-response-files")).to_contain_text("Доработка 2.jpg")
        student.locator("#homework-answer").fill("\n".join(f"Шаг проверки {i}" for i in range(1, 140)))
        student.get_by_role("button", name="Сдать работу").click()
        expect(student.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        expect(student.locator("#homework-attempts .homework-attempt")).to_have_count(2)
        student.locator("#homework-files-close").click()

        # Teacher opens card with 2 submitted galleries; second gallery stays below fold until scrolled
        teacher_photo_requests = []
        teacher.on("request", lambda req: teacher_photo_requests.append(req.url) if "/api/students/homework/" in req.url and "/files/" in req.url else None)
        teacher.set_viewport_size({"width": 390, "height": 640})
        teacher.goto(url + "/teacher?section=homework")
        reviewed_multi = teacher.locator("#teacher-homework-list article").filter(has_text="Упражнение 7")
        reviewed_multi.get_by_role("button", name="Открыть задание").click()
        attempts = teacher.locator("#homework-attempts .homework-attempt")
        expect(attempts).to_have_count(2)
        expect(attempts.nth(0).locator(".homework-photo-gallery img")).to_have_count(7)
        expect(attempts.nth(1).locator(".homework-photo-gallery img")).to_have_count(2)
        assert attempts.nth(0).locator(".homework-photo-gallery img").evaluate_all("imgs => imgs.map(img => img.alt)") == expected_photo_names
        assert attempts.nth(1).locator(".homework-photo-gallery img").evaluate_all("imgs => imgs.map(img => img.alt)") == ["Доработка 1.png", "Доработка 2.jpg"]
        expect(attempts.nth(0).locator(".homework-photo-bar").get_by_role("button", name="Скачать фото одним PDF")).to_be_visible()
        expect(attempts.nth(1).locator(".homework-photo-bar").get_by_role("button", name="Скачать фото одним PDF")).to_be_visible()
        first_thumb = attempts.nth(0).locator(".homework-photo-gallery img").first
        second_attempt_imgs = attempts.nth(1).locator(".homework-photo-gallery img")
        teacher.wait_for_function("el => el.complete && el.naturalWidth > 0", arg=first_thumb.element_handle())
        second_urls = second_attempt_imgs.evaluate_all("imgs => imgs.map(img => img.src)")
        assert not any(photo_url in teacher_photo_requests for photo_url in second_urls), (second_urls, teacher_photo_requests)
        second_attempt_imgs.first.scroll_into_view_if_needed()
        teacher.wait_for_function(
            "imgs => imgs.every(img => img.complete && img.naturalWidth > 0)",
            arg=attempts.nth(1).locator(".homework-photo-gallery").evaluate_handle("el => [...el.querySelectorAll('img')]"),
        )
        assert all(photo_url in teacher_photo_requests for photo_url in second_urls)
        attempts.nth(1).locator(".homework-photo-thumb").first.click()
        expect(teacher.locator("#homework-photo-dialog")).to_be_visible()
        expect(teacher.locator("#homework-photo-title")).to_have_text("Доработка 1.png")
        expect(teacher.locator("#homework-photo-counter")).to_have_text("Фото 1 из 2")
        teacher.locator("#homework-photo-dialog").get_by_role("button", name="К заданию").click()
        assert teacher.locator("#homework-files-dialog").evaluate("el => el.scrollWidth <= el.clientWidth + 1")
        # Stale legacy review button in another tab after accept + reopen is rejected with 409
        teacher_tab_b = teacher.context.new_page()
        try:
            teacher_tab_b.goto(url + "/teacher?section=homework")
            tab_b_row = teacher_tab_b.locator("#teacher-homework-list article").filter(has_text="Упражнение 7")
            tab_b_row.get_by_role("button", name="Открыть задание").click()
            teacher_tab_b.get_by_role("button", name="Изменить статус").click()
            teacher_tab_b.locator("#homework-status-select").select_option("accepted")
            teacher_tab_b.get_by_role("button", name="Сохранить статус").click()
            expect(teacher_tab_b.locator("#homework-card-badges .homework-status-badge")).to_have_text("Принято")
            teacher_tab_b.get_by_role("button", name="Изменить статус").click()
            teacher_tab_b.locator("#homework-status-select").select_option("submitted")
            teacher_tab_b.get_by_role("button", name="Сохранить статус").click()
            expect(teacher_tab_b.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
            teacher_tab_b.locator("#homework-files-close").click()
        finally:
            teacher_tab_b.close()
        teacher.locator("#homework-accept").click()
        expect(teacher.locator("#homework-file-error")).to_have_text("Статус задания уже изменился. Обновите карточку.")
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")

        teacher.locator("#homework-files-close").click()
        teacher.set_viewport_size({"width": 1200, "height": 780})

        teacher.goto(url + "/teacher?section=homework")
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
            for secret_url in ("/api/teacher/self-study", "/api/teacher/schedule", file_download_href):
                status_code = denied_page.evaluate(
                    "async (path) => (await fetch(path, { cache: 'no-store' })).status", secret_url,
                )
                assert status_code in (401, 403), (secret_url, status_code)
        anonymous_context.close()

        run_desktop_homework_files_e2e(browser, url, "Newpass8", errors)
        run_schedule_and_progress_e2e(browser, url, errors)

        assert not errors, errors
        assert not live_http, live_http
        print("Chrome passed: roster, enrollment, password reset, account switching, portal, homework, phone verification, self-study, schedule, topic progress and guest compatibility")
        browser.close()


def run_desktop_homework_files_e2e(browser, url, student_password, errors):
    teacher_ctx = browser.new_context(viewport={"width": 1280, "height": 850}, accept_downloads=True)
    student_ctx = browser.new_context(viewport={"width": 1280, "height": 850}, accept_downloads=True)
    teacher = teacher_ctx.new_page()
    student = student_ctx.new_page()
    for page in (teacher, student):
        page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        teacher.goto(url + "/teacher")
        teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher.get_by_role("button", name="Войти").click()
        expect(teacher.get_by_role("heading", name="Сегодня")).to_be_visible()

        # Create a dedicated lesson on the assigned board to verify lesson parity later.
        teacher.get_by_role("link", name="Мои доски").click()
        teacher.get_by_role("link", name="Прошлый урок").click()
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        teacher.get_by_role("button", name="Занятия", exact=True).click()
        teacher.get_by_label("Тема нового занятия").fill("Алгебра — файлы ДЗ")
        teacher.get_by_role("button", name="Создать занятие").click()
        expect(teacher.locator("#board-title")).to_have_text("Алгебра — файлы ДЗ")
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        lesson_id = teacher.url.split("/board/")[1].split("?")[0]

        # Teacher creates homework from cabinet form: visible limits, dropzone, multi-file, partial error, replace & retry.
        teacher.goto(url + "/teacher?section=homework")
        teacher.get_by_role("button", name="Новое задание").click()
        expect(teacher.locator("#homework-initial-limits")).to_contain_text("До 5 файлов")
        expect(teacher.locator("#homework-initial-limits")).to_contain_text("10 МиБ")
        expect(teacher.locator("#homework-target-student option:checked")).to_have_text("Анна (anna)")
        expect(teacher.locator("#homework-target-board option:checked")).to_have_text("Прошлый урок")
        teacher.locator("#homework-target-lesson").select_option(lesson_id)

        task_text = "Десктопный цикл ДЗ"
        teacher.get_by_label("Что сделать").fill(task_text)
        due_str = (datetime.now() + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M")
        teacher.get_by_label("Срок сдачи по местному времени").fill(due_str)

        pdf_v1 = synthetic_pdf("desktop-v1")
        pdf_v2 = synthetic_pdf("desktop-v2-replaced")
        pdf_extra = synthetic_pdf("desktop-extra")
        pdf_retry = synthetic_pdf("desktop-retry")

        # Drag-and-drop first PDF onto #homework-initial-drop.
        teacher.evaluate(
            """([b64, name]) => {
                const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
                const dt = new DataTransfer();
                dt.items.add(new File([bytes], name, { type: "application/pdf" }));
                const drop = document.getElementById("homework-initial-drop");
                drop.dispatchEvent(new DragEvent("dragover", { bubbles: true, cancelable: true, dataTransfer: dt }));
                drop.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: dt }));
            }""",
            [b64encode(pdf_v1).decode(), "Условие-v1.pdf"],
        )
        # Multi-select a corrupt PDF and a valid PDF via #homework-initial-file.
        teacher.locator("#homework-initial-file").set_input_files([
            {"name": "Битый.pdf", "mimeType": "application/pdf", "buffer": b"not-a-valid-pdf"},
            {"name": "Приложение.pdf", "mimeType": "application/pdf", "buffer": pdf_extra},
        ])
        expect(teacher.locator("#homework-initial-queue li")).to_have_count(3)
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()

        # Partial failure: valid files saved, corrupt file shows per-file error, typed text & targets preserved.
        expect(teacher.locator("#homework-form")).to_be_visible()
        expect(teacher.locator("#homework-text")).to_have_value(task_text)
        expect(teacher.locator("#homework-form-uploaded")).to_contain_text("Условие-v1.pdf")
        expect(teacher.locator("#homework-form-uploaded")).to_contain_text("Приложение.pdf")
        bad_item = teacher.locator("#homework-initial-queue li").filter(has_text="Битый.pdf")
        expect(bad_item.locator(".homework-upload-error")).to_be_visible()
        bad_item.get_by_role("button", name="Убрать из очереди Битый.pdf").click()
        expect(teacher.locator("#homework-initial-queue")).to_be_hidden()

        # Direct «Заменить» on an uploaded teacher material inside #homework-form without losing typed text.
        with teacher.expect_file_chooser() as rep_chooser:
            teacher.locator("#homework-form-uploaded").get_by_role("button", name="Заменить Условие-v1.pdf").click()
        rep_chooser.value.set_files({
            "name": "Условие-v2.pdf", "mimeType": "application/pdf", "buffer": pdf_v2,
        })
        expect(teacher.locator("#homework-form-uploaded")).to_contain_text("Условие-v2.pdf")
        expect(teacher.locator("#homework-form-uploaded")).not_to_contain_text("Условие-v1.pdf")
        expect(teacher.locator("#homework-form-uploaded")).to_contain_text("Приложение.pdf")
        expect(teacher.locator("#homework-text")).to_have_value(task_text)

        # Transient network error on additional upload -> per-file retry succeeds without duplicating assignment/files.
        teacher.route("**/api/students/homework/*/files/*?upload", lambda r: r.abort("failed"), times=1)
        teacher.locator("#homework-initial-file").set_input_files({
            "name": "Повтор.pdf", "mimeType": "application/pdf", "buffer": pdf_retry,
        })
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        retry_item = teacher.locator("#homework-initial-queue li").filter(has_text="Повтор.pdf")
        expect(retry_item.locator(".homework-upload-error")).to_be_visible()
        retry_item.get_by_role("button", name="Повторить загрузку Повтор.pdf").click()
        expect(teacher.locator("#homework-form-uploaded")).to_contain_text("Повтор.pdf")
        expect(teacher.locator("#homework-initial-queue")).to_be_hidden()
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        expect(teacher.locator("#homework-dialog")).to_be_hidden()
        expect(teacher.locator("#teacher-homework-list article").filter(has_text=task_text)).to_have_count(1)

        # Student desktop login: download teacher PDF, upload 2 files, replace draft file without losing comment, submit.
        student.goto(url + "/student")
        student.locator("#student-login").get_by_label("Логин ученика").fill("anna")
        student.get_by_label("Пароль ученика").fill(student_password)
        student.get_by_role("button", name="Войти").click()
        expect(student.get_by_role("heading", name="Анна", exact=True)).to_be_visible()
        student.goto(url + "/student?section=homework")
        s_row = student.locator("#portal-homework article").filter(has_text=task_text)
        s_row.get_by_role("button", name="Открыть задание").click()
        expect(student.locator("#homework-upload-help")).to_contain_text("До 5 документов")
        with student.expect_download() as mat_dl:
            student.locator("#homework-materials").get_by_role("link", name="Скачать Условие-v2.pdf").click()
        assert mat_dl.value.path().read_bytes() == pdf_v2

        draft_comment = "Черновик комментария ученика"
        student.locator("#homework-answer").fill(draft_comment)
        ans1_draft = synthetic_pdf("student-ans1-draft")
        ans1_final = synthetic_pdf("student-ans1-final")
        ans1_photo = homework_photo((48, 48), "PNG")
        student.locator("#homework-file-picker").set_input_files([
            {"name": "Ответ-черновик.pdf", "mimeType": "application/pdf", "buffer": ans1_draft},
            {"name": "Лист-1.png", "mimeType": "image/png", "buffer": ans1_photo},
        ])
        expect(student.locator("#homework-response-files")).to_contain_text("Ответ-черновик.pdf")
        expect(student.locator("#homework-response-files")).to_contain_text("Лист-1.png")
        with student.expect_file_chooser() as s_rep:
            student.locator("#homework-response-files").get_by_role("button", name="Заменить Ответ-черновик.pdf").click()
        s_rep.value.set_files({
            "name": "Ответ-финал.pdf", "mimeType": "application/pdf", "buffer": ans1_final,
        })
        expect(student.locator("#homework-response-files")).to_contain_text("Ответ-финал.pdf")
        expect(student.locator("#homework-response-files")).not_to_contain_text("Ответ-черновик.pdf")
        expect(student.locator("#homework-response-files")).to_contain_text("Лист-1.png")
        expect(student.locator("#homework-answer")).to_have_value(draft_comment)

        student.get_by_role("button", name="Сдать работу").click()
        expect(student.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        expect(student.locator("#homework-attempts")).to_contain_text("Попытка 1")
        student.locator("#homework-files-close").click()

        # Teacher returns attempt 1 with revised deadline.
        teacher.reload()
        t_row = teacher.locator("#teacher-homework-list article").filter(has_text=task_text)
        expect(t_row.locator(".homework-status-badge")).to_have_text("На проверке")
        t_row.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-attempts")).to_contain_text("Попытка 1")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Ответ-финал.pdf")
        expect(teacher.locator("#homework-attempts")).to_contain_text("Лист-1.png")
        teacher.locator("#homework-review-text").fill("Уточните шаг 2")
        revised_due = (datetime.now() + timedelta(hours=16)).strftime("%Y-%m-%dT%H:%M")
        teacher.locator("#homework-revised-due").fill(revised_due)
        teacher.locator("#homework-return").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("На доработке")
        teacher.locator("#homework-files-close").click()

        # Student submits 2nd attempt.
        student.reload()
        s_row = student.locator("#portal-homework article").filter(has_text=task_text)
        expect(s_row.locator(".homework-status-badge")).to_have_text("На доработке")
        s_row.get_by_role("button", name="Открыть задание").click()
        expect(student.locator("#homework-attempts")).to_contain_text("Уточните шаг 2")
        student.locator("#homework-file-picker").set_input_files({
            "name": "Ответ-2.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("student-ans2"),
        })
        expect(student.locator("#homework-response-files")).to_contain_text("Ответ-2.pdf")
        student.locator("#homework-answer").fill("Исправила шаг 2")
        student.get_by_role("button", name="Сдать работу").click()
        expect(student.locator("#homework-card-badges .homework-status-badge")).to_have_text("На проверке")
        expect(student.locator("#homework-attempts .homework-attempt")).to_have_count(2)
        expect(student.locator("#homework-attempts")).to_contain_text("Попытка 2")
        student.locator("#homework-files-close").click()

        # Teacher accepts 2nd attempt.
        teacher.reload()
        t_row = teacher.locator("#teacher-homework-list article").filter(has_text=task_text)
        t_row.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-attempts .homework-attempt")).to_have_count(2)
        expect(teacher.locator("#homework-attempts")).to_contain_text("Ответ-2.pdf")
        teacher.locator("#homework-review-text").fill("Отлично")
        teacher.locator("#homework-accept").click()
        expect(teacher.locator("#homework-card-badges .homework-status-badge")).to_have_text("Принято")
        teacher.locator("#homework-files-close").click()

        # Reload persistence & lesson parity for both teacher and student.
        teacher.reload()
        expect(teacher.locator("#teacher-homework-list article").filter(has_text=task_text).locator(
            ".homework-status-badge",
        )).to_have_text("Принято")
        teacher.goto(f"{url}/board/{lesson_id}?lesson=1")
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        teacher.get_by_role("button", name="Домашнее задание", exact=True).click()
        t_lesson_row = teacher.locator("#homework-list article").filter(has_text=task_text)
        expect(t_lesson_row.locator(".homework-status-badge")).to_have_text("Принято")
        t_lesson_row.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-materials")).to_contain_text("Условие-v2.pdf")
        expect(teacher.locator("#homework-attempts .homework-attempt")).to_have_count(2)
        teacher.locator("#homework-files-close").click()
        teacher.locator("#homework-dialog").get_by_role("button", name="Закрыть", exact=True).click()

        student.goto(f"{url}/student/board/{lesson_id}?lesson=1")
        expect(student.locator("#status")).to_have_text("Сохранено")
        student.get_by_role("button", name="Домашнее задание", exact=True).click()
        s_lesson_row = student.locator("#homework-list article").filter(has_text=task_text)
        expect(s_lesson_row.locator(".homework-status-badge")).to_have_text("Принято")
        s_lesson_row.get_by_role("button", name="Открыть задание").click()
        expect(student.locator("#homework-materials")).to_contain_text("Условие-v2.pdf")
        expect(student.locator("#homework-attempts .homework-attempt")).to_have_count(2)
        student.locator("#homework-files-close").click()
        student.locator("#homework-dialog").get_by_role("button", name="Закрыть", exact=True).click()

        run_homework_form_regressions(teacher, url, lesson_id)
    finally:
        teacher_ctx.close()
        student_ctx.close()


def run_homework_form_regressions(teacher, url, lesson_id):
    teacher.goto(f"{url}/board/{lesson_id}?lesson=1")
    expect(teacher.locator("#status")).to_have_text("Сохранено")
    teacher.get_by_role("button", name="Домашнее задание", exact=True).click()
    expect(teacher.locator("#homework-dialog")).to_be_visible()

    due_str = (datetime.now() + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M")

    # Seed a text-only assignment on the board for editor-switch & file-only conversion checks.
    other_text = "Текстовое задание для регрессий"
    teacher.locator("#homework-new").click()
    teacher.locator("#homework-text").fill(other_text)
    teacher.locator("#homework-due").fill(due_str)
    teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
    expect(teacher.locator("#homework-form")).to_be_hidden()
    expect(teacher.locator("#homework-list article").filter(has_text=other_text)).to_have_count(1)

    # Regression 1: Delaying the first queued PDF while clicking «Изменить» on another assignment
    # must lock editor switching and keep both queued PDFs on the original assignment.
    queued_text = "Задание с двумя PDF в очереди"
    q_pdf1 = synthetic_pdf("queue-lock-1")
    q_pdf2 = synthetic_pdf("queue-lock-2")
    held = []

    def hold_first_upload(route):
        held.append(route)

    teacher.route("**/api/boards/*/homework-with-file", hold_first_upload, times=1)
    teacher.locator("#homework-new").click()
    teacher.locator("#homework-text").fill(queued_text)
    teacher.locator("#homework-due").fill(due_str)
    teacher.locator("#homework-initial-file").set_input_files([
        {"name": "Очередь-1.pdf", "mimeType": "application/pdf", "buffer": q_pdf1},
        {"name": "Очередь-2.pdf", "mimeType": "application/pdf", "buffer": q_pdf2},
    ])
    teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
    for _ in range(100):
        if held:
            break
        teacher.wait_for_timeout(50)
    assert len(held) == 1, "Expected first upload to be intercepted"

    other_row = teacher.locator("#homework-list article").filter(has_text=other_text)
    other_edit = other_row.get_by_role("button", name="Изменить")
    expect(other_edit).to_be_disabled()
    expect(teacher.locator("#homework-new")).to_be_disabled()
    expect(teacher.locator('#homework-dialog button[data-close="homework-dialog"]')).to_be_disabled()
    other_edit.evaluate("btn => btn.click()")
    expect(teacher.locator("#homework-text")).to_have_value(queued_text)

    held[0].continue_()
    expect(teacher.locator("#homework-form")).to_be_hidden()
    queued_row = teacher.locator("#homework-list article").filter(has_text=queued_text)
    expect(queued_row).to_have_count(1)
    queued_row.get_by_role("button", name="Открыть задание").click()
    expect(teacher.locator("#homework-materials")).to_contain_text("Очередь-1.pdf")
    expect(teacher.locator("#homework-materials")).to_contain_text("Очередь-2.pdf")
    teacher.locator("#homework-files-close").click()

    other_row.get_by_role("button", name="Открыть задание").click()
    expect(teacher.locator("#homework-materials")).to_contain_text("Файлов пока нет.")
    teacher.locator("#homework-files-close").click()

    # Regression 3: Text-only assignment can become file-only in a single atomic save.
    file_only_pdf = synthetic_pdf("text-to-file-only")
    other_row.get_by_role("button", name="Изменить").click()
    expect(teacher.locator("#homework-text")).to_have_value(other_text)
    teacher.locator("#homework-text").fill("")
    teacher.locator("#homework-initial-file").set_input_files({
        "name": "Только-файл.pdf", "mimeType": "application/pdf", "buffer": file_only_pdf,
    })
    teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
    expect(teacher.locator("#homework-error")).to_be_hidden()
    expect(teacher.locator("#homework-form")).to_be_hidden()
    expect(teacher.locator("#homework-list article").filter(has_text=other_text)).to_have_count(0)
    converted_row = teacher.locator("#homework-list article").filter(has_text="Только-файл.pdf")
    expect(converted_row).to_have_count(1)
    converted_row.get_by_role("button", name="Открыть задание").click()
    expect(teacher.locator("#homework-file-instructions")).to_be_hidden()
    expect(teacher.locator("#homework-materials")).to_contain_text("Только-файл.pdf")
    teacher.locator("#homework-files-close").click()

    # Regression 2: At capacity (limit=1), a server-committed upload whose response is dropped
    # reconciles against refreshed file IDs instead of failing the quota check indefinitely.
    previous_limit = os.environ.get("DESK_HOMEWORK_MAX_DOCUMENTS")
    os.environ["DESK_HOMEWORK_MAX_DOCUMENTS"] = "1"
    try:
        cap_text_a = "Лимит 1 — авто-сверка"
        cap_text_b = "Лимит 1 — повтор после обрыва"
        for label in (cap_text_a, cap_text_b):
            teacher.locator("#homework-new").click()
            teacher.locator("#homework-text").fill(label)
            teacher.locator("#homework-due").fill(due_str)
            teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
            expect(teacher.locator("#homework-form")).to_be_hidden()

        def commit_and_drop(route):
            response = route.fetch()
            assert response.status in (200, 201), response.status
            route.abort("failed")

        # 2a: Server commits upload and drops response, immediate metadata refresh reconciles it.
        row_a = teacher.locator("#homework-list article").filter(has_text=cap_text_a)
        row_a.get_by_role("button", name="Изменить").click()
        expect(teacher.locator("#homework-initial-limits")).to_contain_text("До 1 файлов")
        teacher.route("**/api/students/homework/*/files/*?upload", commit_and_drop, times=1)
        teacher.locator("#homework-initial-file").set_input_files({
            "name": "Сверка-1.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("cap-reconcile-a"),
        })
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        expect(teacher.locator("#homework-form")).to_be_hidden()
        row_a.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-materials")).to_contain_text("Сверка-1.pdf")
        teacher.locator("#homework-files-close").click()

        # 2b: Server commits upload and drops response AND immediate refresh fails transiently ->
        # clicking «Повторить» at capacity reconciles the committed file instead of failing quota.
        row_b = teacher.locator("#homework-list article").filter(has_text=cap_text_b)
        row_b.get_by_role("button", name="Изменить").click()
        expect(teacher.locator("#homework-initial-limits")).to_contain_text("До 1 файлов")
        teacher.route("**/api/students/homework/*/files/*?upload", commit_and_drop, times=1)
        teacher.route("**/api/students/homework/*/files", lambda r: r.abort("failed"), times=1)
        teacher.locator("#homework-initial-file").set_input_files({
            "name": "Сверка-повтор.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("cap-reconcile-b"),
        })
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        retry_row = teacher.locator("#homework-initial-queue li").filter(has_text="Сверка-повтор.pdf")
        expect(retry_row.locator(".homework-upload-error")).to_be_visible()
        retry_row.get_by_role("button", name="Повторить загрузку Сверка-повтор.pdf").click()
        expect(teacher.locator("#homework-form-uploaded")).to_contain_text("Сверка-повтор.pdf")
        expect(teacher.locator("#homework-initial-queue")).to_be_hidden()
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        expect(teacher.locator("#homework-form")).to_be_hidden()

        # 2c: Same reconciliation on atomic create (homework-with-file) at capacity.
        cap_create_text = "Лимит 1 — создание с обрывом"
        teacher.locator("#homework-new").click()
        expect(teacher.locator("#homework-initial-limits")).to_contain_text("До 1 файлов")
        teacher.locator("#homework-text").fill(cap_create_text)
        teacher.locator("#homework-due").fill(due_str)
        teacher.route("**/api/boards/*/homework-with-file", commit_and_drop, times=1)
        teacher.locator("#homework-initial-file").set_input_files({
            "name": "Создание-сверка.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("cap-create"),
        })
        teacher.get_by_role("button", name="Сохранить задание", exact=True).click()
        expect(teacher.locator("#homework-form")).to_be_hidden()
        row_c = teacher.locator("#homework-list article").filter(has_text=cap_create_text)
        expect(row_c).to_have_count(1)
        row_c.get_by_role("button", name="Открыть задание").click()
        expect(teacher.locator("#homework-materials")).to_contain_text("Создание-сверка.pdf")
        teacher.locator("#homework-files-close").click()

        # 2d: Same reconciliation in #homework-files-dialog at capacity.
        row_b.get_by_role("button", name="Открыть задание").click()
        teacher.locator("#homework-materials").get_by_role("button", name="Убрать Сверка-повтор.pdf").click()
        expect(teacher.locator("#homework-materials")).to_contain_text("Файлов пока нет.")
        teacher.route("**/api/students/homework/*/files/*?upload", commit_and_drop, times=1)
        teacher.route("**/api/students/homework/*/files", lambda r: r.abort("failed"), times=1)
        teacher.locator("#homework-file-picker").set_input_files({
            "name": "Диалог-сверка.pdf", "mimeType": "application/pdf", "buffer": synthetic_pdf("cap-dialog"),
        })
        dlg_retry = teacher.locator("#homework-upload-queue li").filter(has_text="Диалог-сверка.pdf")
        expect(dlg_retry.locator(".homework-upload-error")).to_be_visible()
        dlg_retry.get_by_role("button", name="Повторить загрузку Диалог-сверка.pdf").click()
        expect(teacher.locator("#homework-materials")).to_contain_text("Диалог-сверка.pdf")
        expect(teacher.locator("#homework-upload-queue")).to_be_hidden()
        teacher.locator("#homework-files-close").click()
    finally:
        if previous_limit is None:
            os.environ.pop("DESK_HOMEWORK_MAX_DOCUMENTS", None)
        else:
            os.environ["DESK_HOMEWORK_MAX_DOCUMENTS"] = previous_limit
    teacher.locator("#homework-dialog").get_by_role("button", name="Закрыть", exact=True).click()


def run_schedule_and_progress_e2e(browser, url, errors):
    teacher_ctx = browser.new_context(viewport={"width": 1280, "height": 850})
    teacher = teacher_ctx.new_page()
    teacher.on("pageerror", lambda error: errors.append(str(error)))
    try:
        teacher.goto(url + "/teacher")
        teacher.get_by_label("Пароль преподавателя").fill(PASSWORD)
        teacher.get_by_role("button", name="Войти").click()
        expect(teacher.get_by_role("heading", name="Сегодня")).to_be_visible()

        # Add a second student with no study plan yet, and set Anna's plan to 1 done + 1 current.
        teacher.get_by_role("link", name="Ученики").click()
        teacher.get_by_role("button", name="Добавить ученика").click()
        teacher.get_by_label("Имя ученика").fill("Виктор")
        teacher.get_by_label("Логин", exact=True).fill("viktor")
        teacher.get_by_role("button", name="Добавить", exact=True).click()
        expect(teacher.locator("#roster-list")).to_contain_text("Виктор")

        anna_roster = teacher.locator("#roster-list article").filter(has_text="Анна")
        viktor_roster = teacher.locator("#roster-list article").filter(has_text="Виктор")
        anna_roster.get_by_role("button", name="Карточка", exact=True).click()
        teacher.locator('[data-profile-tab="plan"]').click()
        teacher.get_by_role("button", name="Добавить тему").click()
        teacher.locator("#topic-title").fill("Дроби")
        teacher.locator("#topic-status").select_option("done")
        teacher.locator("#topic-save").click()
        expect(teacher.locator("#topic-dialog")).to_be_hidden()
        teacher.locator("#profile-details-close").click()

        # Verify topic progress on «Ученики» cards (active plan + empty plan).
        expect(anna_roster).to_contain_text("Пройдено 1 из 2")
        expect(anna_roster).to_contain_text("Текущая тема: Уравнения")
        expect(anna_roster.locator("progress.student-progress-meter")).to_have_attribute("value", "1")
        expect(anna_roster.locator("progress.student-progress-meter")).to_have_attribute("max", "2")
        expect(viktor_roster).to_contain_text("План обучения пока не задан")
        for width, height in ((1280, 850), (768, 1024), (390, 820)):
            teacher.set_viewport_size({"width": width, "height": height})
            assert teacher.evaluate("document.documentElement.scrollWidth <= innerWidth"), ("roster", width, height)
        teacher.set_viewport_size({"width": 1280, "height": 850})

        # Navigate to «Сегодня» and verify student progress overview + empty schedule state.
        teacher.get_by_role("link", name="Сегодня").click()
        expect(teacher.get_by_role("heading", name="Расписание занятий")).to_be_visible()
        expect(teacher.locator("#teacher-schedule")).to_contain_text("Занятий в расписании пока нет.")
        anna_today = teacher.locator("#teacher-progress article").filter(has_text="Анна")
        viktor_today = teacher.locator("#teacher-progress article").filter(has_text="Виктор")
        expect(anna_today).to_contain_text("Пройдено 1 из 2")
        expect(anna_today).to_contain_text("Текущая тема: Уравнения")
        expect(anna_today.locator("progress.student-progress-meter")).to_have_attribute("value", "1")
        expect(viktor_today).to_contain_text("План обучения пока не задан")

        # Create a dated schedule entry for Anna on her assigned board.
        teacher.locator("#schedule-new").click()
        expect(teacher.locator("#schedule-dialog")).to_be_visible()
        teacher.locator("#schedule-student").select_option(label="Анна (anna)")
        expect(teacher.locator("#schedule-board")).to_contain_text("Прошлый урок")
        teacher.locator("#schedule-board").select_option(label="Прошлый урок")
        tomorrow_msk = (datetime.now(timezone.utc) + timedelta(hours=27)).strftime("%Y-%m-%dT15:30:17")
        teacher.locator("#schedule-starts-at").fill(tomorrow_msk)
        teacher.locator("#schedule-duration").fill("60")
        teacher.locator("#schedule-topic").fill("Интегралы")
        teacher.locator("#schedule-note").fill("Подготовить тест")
        teacher.locator("#schedule-form button[type='submit']").click()
        expect(teacher.locator("#schedule-dialog")).to_be_hidden()

        anna_slot = teacher.locator("#teacher-schedule article").filter(has_text="Анна")
        expect(anna_slot).to_contain_text("Интегралы")
        expect(anna_slot).to_contain_text("60 мин")
        expect(anna_slot).to_contain_text("Доска: Прошлый урок")
        expect(anna_slot).to_contain_text("Подготовить тест")
        expect(anna_slot.get_by_role("button", name="Начать урок")).to_be_visible()

        # Create a weekly recurring entry for Viktor (who has no board yet).
        teacher.locator("#schedule-new").click()
        teacher.locator("#schedule-student").select_option(label="Виктор (viktor)")
        teacher.locator("#schedule-kind").select_option("weekly")
        teacher.locator("#schedule-weekday").select_option("5")
        teacher.locator("#schedule-time").fill("17:30")
        teacher.locator("#schedule-duration").fill("45")
        teacher.locator("#schedule-topic").fill("Векторы")
        teacher.locator("#schedule-form button[type='submit']").click()
        expect(teacher.locator("#schedule-dialog")).to_be_hidden()

        viktor_slot = teacher.locator("#teacher-schedule article").filter(has_text="Виктор")
        expect(viktor_slot).to_contain_text("Векторы")
        expect(viktor_slot).to_contain_text("Еженедельно")
        expect(viktor_slot).to_contain_text("45 мин")

        # Edit Anna's schedule entry and verify persistence across reload.
        anna_slot.get_by_role("button", name="Изменить").click()
        expect(teacher.locator("#schedule-dialog")).to_be_visible()
        expect(teacher.locator("#schedule-starts-at")).to_have_value(tomorrow_msk)
        teacher.locator("#schedule-duration").fill("92")
        teacher.locator("#schedule-topic").fill("Определённые интегралы")
        teacher.locator("#schedule-form button[type='submit']").click()
        expect(teacher.locator("#schedule-dialog")).to_be_hidden()
        teacher.reload()
        anna_slot = teacher.locator("#teacher-schedule article").filter(has_text="Анна")
        expect(anna_slot).to_contain_text("Определённые интегралы")
        expect(anna_slot).to_contain_text("92 мин")
        expect(anna_slot).to_contain_text("Доска: Прошлый урок")
        expect(anna_slot.locator("time")).to_have_attribute("datetime", tomorrow_msk[:10] + "T12:30:17.000Z")

        # Responsive layout checks on «Сегодня» across desktop, iPad, and mobile.
        for width, height in ((1280, 850), (768, 1024), (390, 820)):
            teacher.set_viewport_size({"width": width, "height": height})
            assert teacher.evaluate("document.documentElement.scrollWidth <= innerWidth"), ("today", width, height)
        teacher.set_viewport_size({"width": 1280, "height": 850})

        # Quick-enter lesson from scheduled entry -> /board/{id}?lesson=1; repeat reopens same lesson.
        anna_slot.get_by_role("button", name="Начать урок").click()
        teacher.wait_for_url(lambda current: "/board/" in current and "lesson=1" in current)
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        expect(teacher.locator("#board-title")).to_have_text("Определённые интегралы")
        launched_url = teacher.url

        teacher.goto(url + "/teacher")
        anna_slot = teacher.locator("#teacher-schedule article").filter(has_text="Анна")
        expect(anna_slot.get_by_role("button", name="Открыть урок")).to_be_visible()
        anna_slot.get_by_role("button", name="Открыть урок").click()
        teacher.wait_for_url(launched_url)
        expect(teacher.locator("#status")).to_have_text("Сохранено")

        # Quick-enter weekly lesson for Viktor (auto-creates and assigns a board + lesson).
        teacher.goto(url + "/teacher")
        viktor_slot = teacher.locator("#teacher-schedule article").filter(has_text="Виктор")
        viktor_slot.get_by_role("button", name="Начать урок").click()
        teacher.wait_for_url(lambda current: "/board/" in current and "lesson=1" in current)
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        expect(teacher.locator("#board-title")).to_have_text("Векторы")

        # Delete Anna's schedule entry (dismiss first, then accept) and verify lesson board still exists.
        teacher.goto(url + "/teacher")
        anna_slot = teacher.locator("#teacher-schedule article").filter(has_text="Анна")
        teacher.once("dialog", lambda dialog: dialog.dismiss())
        anna_slot.get_by_role("button", name="Удалить").click()
        expect(anna_slot).to_be_visible()
        teacher.once("dialog", lambda dialog: dialog.accept())
        anna_slot.get_by_role("button", name="Удалить").click()
        expect(teacher.locator("#teacher-schedule article").filter(has_text="Определённые интегралы")).to_have_count(0)

        teacher.goto(launched_url)
        expect(teacher.locator("#status")).to_have_text("Сохранено")
        expect(teacher.locator("#board-title")).to_have_text("Определённые интегралы")
    finally:
        teacher_ctx.close()


if __name__ == "__main__":
    main()
