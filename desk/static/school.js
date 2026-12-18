import {
  DEFAULT_HOMEWORK_LIMITS,
  bindDropzone,
  createUploadQueue,
  documentLimitError,
  formatLimitsHint,
  homeworkStatus,
  normalizeLimits,
  overdueBadge,
  saveHomeworkWithFile,
  setupHomeworkFiles,
  statusBadge,
  uploadHomeworkFile,
  validateUploadFile,
} from "./homework-files.js";
import { showCourse } from "./learning.js";
import { renderPlan } from "./plan.js";
import { showSelfStudy } from "./self-study.js";
import { uid } from "./canvas.js";

const el = (id) => document.getElementById(id);
const show = (id, visible = true) => { el(id).hidden = !visible; };
const feedback = (id, text) => {
  el(id).textContent = text;
  show(id, Boolean(text));
};
const message = (error) => error.status ? error.message : "Нет связи с сервером.";
const dateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });
const MOSCOW_OFFSET_SEC = 3 * 3600;
const moscowDateTimeFormat = new Intl.DateTimeFormat("ru", {
  timeZone: "UTC", year: "numeric", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
});
const weekdayShort = ["", "Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];

function moscowDayKey(seconds) {
  return new Date((seconds + MOSCOW_OFFSET_SEC) * 1000).toISOString().slice(0, 10);
}

function moscowLocalInput(seconds) {
  return new Date((seconds + MOSCOW_OFFSET_SEC) * 1000).toISOString().slice(0, 19);
}

function parseMoscowInput(value) {
  if (!value) return NaN;
  const ms = Date.parse(value + "+03:00");
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : NaN;
}

function formatScheduleTime(entry) {
  const nowSec = Math.floor(Date.now() / 1000);
  const key = moscowDayKey(entry.occurs_at);
  const hhmm = moscowLocalInput(entry.occurs_at).slice(11, 16);
  if (key === moscowDayKey(nowSec)) return "Сегодня, " + hhmm + " МСК";
  if (key === moscowDayKey(nowSec + 86400)) return "Завтра, " + hhmm + " МСК";
  return moscowDateTimeFormat.format((entry.occurs_at + MOSCOW_OFFSET_SEC) * 1000) + " МСК";
}

function renderProgressBlock(progress) {
  if (!progress || !progress.total) {
    const empty = node("div", null, "student-progress student-progress-empty");
    empty.append(node("small", "План обучения пока не задан", "student-progress-count"));
    return empty;
  }
  const wrap = node("div", null, "student-progress" + (!progress.current_title ? " student-progress-done" : ""));
  const head = node("div", null, "student-progress-head");
  const countText = `Пройдено ${progress.done} из ${progress.total}`;
  head.append(
    node("span", countText, "student-progress-count"),
    node("span", progress.current_title ? "Текущая тема: " + progress.current_title : "Все темы пройдены", "student-progress-current"),
  );
  const meter = node("progress", null, "plan-meter student-progress-meter");
  meter.max = progress.total;
  meter.value = progress.done;
  meter.setAttribute("aria-label", countText);
  wrap.append(head, meter);
  return wrap;
}

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function localDate(seconds) {
  const date = new Date(seconds * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function button(label, action) {
  const item = node("button", label, "small");
  item.type = "button";
  item.onclick = action;
  return item;
}

function dateNode(ms) {
  const item = node("time", dateFormat.format(ms));
  item.dateTime = new Date(ms).toISOString();
  return item;
}

function submit(form, errorId, action) {
  el(form).onsubmit = async (event) => {
    event.preventDefault();
    const controls = [...event.currentTarget.querySelectorAll('button[type="submit"]:not(:disabled)')];
    if (!controls.length) return;
    controls.forEach(control => { control.disabled = true; });
    feedback(errorId, "");
    try {
      await action(event.submitter);
    } catch (error) {
      feedback(errorId, message(error));
    } finally {
      controls.forEach(control => { control.disabled = false; });
    }
  };
}

function rows(id, children, emptyText) {
  el(id).replaceChildren(...(children.length ? children : [node("p", emptyText)]));
}

const channelNames = { telegram: "Telegram", whatsapp: "WhatsApp", sms: "SMS" };

const reminderText = {
  pending: "Ожидает отправки",
  sending: "Отправляется",
  sent: "Напоминание отправлено",
  failed: "Напоминание отклонено",
  unknown: "Статус отправки неизвестен",
};

function homeworkRow(task, options = {}) {
  const item = node("article", null, "school-entry");
  const content = node("div");
  const status = homeworkStatus(task);
  const expired = Number.isFinite(task.due) && task.due * 1000 <= Date.now();
  const heading = node("div", null, "homework-entry-heading");
  if (options.link) {
    const link = node("a", task.title);
    link.href = (options.teacher ? "/board/" : "/student/board/") + (task.lesson || task.board) + "?lesson=1";
    if (options.teacher) content.append(node("small", task.student_name));
    if (task.day) content.append(node("small", new Date(task.day + "T12:00").toLocaleDateString("ru")));
    heading.append(link);
  }
  heading.append(statusBadge(status));
  if (expired && status !== "accepted") heading.append(overdueBadge());
  content.append(heading, node("p", task.text || task.material_name || "Домашнее задание"), dateNode(task.due * 1000));
  if (options.edit && task.reminder && !(task.reminder === "pending" && expired)) {
    content.append(node("small", reminderText[task.reminder]));
  }
  item.append(content);
  if (options.edit || options.files || options.remove) {
    const controls = node("div", null, "school-task-actions");
    if (options.files) controls.append(button("Открыть задание", () => options.files(task)));
    if (options.edit) controls.append(
      button("Изменить", () => options.edit(task)),
      ...(task.submission_status === "submitted" ? [] : [
        button(task.completed ? "Возобновить" : "Завершить", () => options.change(task, task.completed ? "reopen" : "complete")),
      ]),
    );
    if (options.remove) controls.append(button("Удалить", event => options.remove(task, event.currentTarget)));
    item.append(controls);
  }
  return item;
}

const teacherPanels = {
  today: "teacher-today", boards: "board-library", students: "student-roster",
  homework: "teacher-homework", lessons: "teacher-homework", profile: "teacher-profile",
  "self-study": "teacher-self-study",
};

function selectNav(container, section) {
  for (const link of el(container).querySelectorAll("[data-section]")) {
    if (link.dataset.section === section) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function cabinetLink(label, href, className) {
  const link = node("a", label, className);
  link.href = href;
  return link;
}

function lessonRow(record, teacher) {
  const row = node("article", null, "school-entry");
  const text = node("div");
  text.append(cabinetLink(record.title, (teacher ? "/board/" : "/student/board/") + record.id + "?lesson=1"));
  if (record.day) text.append(dateNode(new Date(record.day + "T12:00:00")));
  if (record.board_title) text.append(node("small", record.board_title));
  row.append(text);
  return row;
}

function confirmHomeworkDeletion(task) {
  const answers = task.submission_status ? " Задание уже содержит ответы ученика. Они будут удалены вместе с ним." : "";
  return window.confirm("Удалить домашнее задание?" + answers);
}

function upcomingRows(data, teacher, files) {
  const options = { link: true, teacher, files };
  const items = data.homework.map(task => homeworkRow(task, options));
  if (data.overdue.length) {
    items.push(node("h3", "Просроченные"), ...data.overdue.map(task => homeworkRow(task, options)));
  }
  return items;
}

function recentPanel(target, recent, teacher) {
  const panel = el(target);
  panel.replaceChildren(node("h2", "Продолжить занятие"));
  if (!recent) {
    panel.append(node("p", teacher ? "Создайте доску или выберите ученика, чтобы начать занятие."
      : "Здесь появится последнее занятие после назначения доски."));
    return;
  }
  panel.append(node("strong", recent.lesson_title || recent.title));
  if (recent.student_name && teacher) panel.append(node("p", recent.student_name));
  if (recent.day) panel.append(dateNode(new Date(recent.day + "T12:00:00")));
  panel.append(cabinetLink("Открыть занятие",
    (teacher ? "/board/" : "/student/board/") + recent.lesson + "?lesson=1", "cabinet-link primary"));
}

export function setupSchool({ api, getClientId, entrance, teacherSession, createBoard }) {
  const openFiles = setupHomeworkFiles(api);
  const teacherFiles = task => openFiles(task, false, options => teacherPortal(filters.get("section") || "today", options));
  const studentFiles = task => openFiles(task, true, options => portal(options));
  let notes;
  let assignment;
  let homework;
  let profile;
  let lessons;
  let scheduleEditing = null;
  let scheduleBoardRequest = 0;
  let selectedChannel = "off";
  const passwordMinLength = el("student-new-password").minLength;

  const boardApi = (id, action, payload, student = false) => {
    const headers = { "X-Desk-Client": getClientId() };
    if (student) headers["X-Desk-Role"] = "student";
    return api("/api/boards/" + id + "/" + action, payload, headers);
  };

  const enrollmentToken = () => /^[A-Za-z0-9_-]{43}$/.test(location.hash.slice(1)) ? location.hash.slice(1) : null;

  function togglePassword(control, visible) {
    const field = el(control.getAttribute("aria-controls"));
    field.type = visible ? "text" : "password";
    const label = visible ? "Скрыть пароль" : "Показать пароль";
    control.setAttribute("aria-label", label);
    control.title = label;
    control.toggleAttribute("data-visible", visible);
  }

  for (const control of document.querySelectorAll(".password-toggle")) {
    control.onclick = () => togglePassword(control, !control.hasAttribute("data-visible"));
  }

  function studentEntrance(title, note, form) {
    entrance(title, note);
    for (const control of document.querySelectorAll(".password-toggle")) togglePassword(control, false);
    show("login-switch", form !== "student-login");
    if (form) {
      show(form);
      el(form).querySelector("input").focus();
    }
  }

  function requireStudent() {
    localStorage.removeItem("desk-student");
    studentEntrance("Кабинет ученика", "Введите логин, который выдал преподаватель.", "student-login");
  }

  function register() {
    if (!enrollmentToken()) {
      studentEntrance("Ссылка неполная", "Откройте ссылку целиком, включая часть после #, или попросите преподавателя прислать новую.");
      return;
    }
    studentEntrance("Установка пароля ученика", `Придумайте пароль из ${passwordMinLength} или более символов.`, "student-register");
  }

  el("forgot-password").onclick = () => {
    el("student-recovery-name").value = el("student-login-name").value;
    studentEntrance("Сброс пароля ученика", "Укажите логин. После подтверждения преподаватель пришлёт одноразовую ссылку.", "student-recovery");
  };

  submit("student-recovery", "login-error", async () => {
    await api("/api/student/password-reset", { username: el("student-recovery-name").value.trim().toLowerCase() });
    studentEntrance("Запрос принят", "Если этот логин зарегистрирован, преподаватель получит запрос на сброс пароля.");
  });

  submit("student-login", "login-error", async () => {
    await api("/api/student/login", {
      username: el("student-login-name").value.trim().toLowerCase(),
      password: el("student-login-password").value,
    });
    location.reload();
  });
  submit("student-register", "login-error", async () => {
    const token = enrollmentToken();
    if (!token) return register();
    const password = el("student-new-password").value;
    if ([...password].length < passwordMinLength) {
      feedback("login-error", `Пароль должен содержать не менее ${passwordMinLength} символов.`);
      el("student-new-password").focus();
      return;
    }
    if (password !== el("student-confirm-password").value) {
      feedback("login-error", "Пароли не совпадают.");
      el("student-confirm-password").focus();
      return;
    }
    await api("/api/student/register", { token, password });
    localStorage.removeItem("desk-student");
    location.replace("/student");
  });
  el("student-logout").onclick = async () => {
    try {
      await api("/api/student/logout", {});
      localStorage.removeItem("desk-student");
      requireStudent();
    } catch (error) {
      feedback("student-cabinet-error", message(error));
    }
  };

  const filters = new URLSearchParams(location.search);
  const filterValues = () => {
    const query = new URLSearchParams(filters);
    if (filters.get("due")) {
      const date = new Date(filters.get("due") + "T00:00:00");
      if (Number.isFinite(date.getTime())) {
        query.set("from", date.getTime() / 1000);
        date.setDate(date.getDate() + 1);
        query.set("before", date.getTime() / 1000);
      }
    }
    return query;
  };
  function cabinet(teacher, section, values = {}) {
    const query = new URLSearchParams(values);
    query.set("section", section);
    return api((teacher ? "/api/students/cabinet?" : "/api/student/cabinet?") + query);
  }

  function showTeacher(section) {
    teacherSession();
    show("entrance", false);
    show("dashboard");
    for (const id of new Set(Object.values(teacherPanels))) show(id, id === teacherPanels[section]);
    selectNav("dashboard", section);
    feedback("teacher-error", "");
  }

  function showTeacherError(error) {
    if (error.status === 401) {
      localStorage.removeItem("desk-teacher-session");
      entrance("Кабинет преподавателя", "Войдите, чтобы открыть свои доски.", true);
    } else {
      entrance("Кабинет недоступен", message(error), false, true);
    }
  }

  function listFilters(target, section, fields, more, base = location.pathname) {
    const form = node("form", null, "cabinet-filters");
    form.action = base;
    const sectionInput = node("input");
    sectionInput.type = "hidden";
    sectionInput.name = "section";
    sectionInput.value = section;
    form.append(sectionInput);
    for (const [name, label, type] of fields) {
      const container = node("label", label);
      const control = node(type === "select" ? "select" : "input");
      control.name = name;
      if (type === "select") {
        for (const [value, title] of [["", "Все"], ["open", "Актуальные"], ["overdue", "Просроченные"], ["review", "На проверке"], ["done", "Завершённые"]]) {
          const option = node("option", title);
          option.value = value;
          control.append(option);
        }
      } else {
        control.type = type || "search";
        control.maxLength = 160;
      }
      control.value = filters.get(name) || "";
      container.append(control);
      form.append(container);
    }
    const submitButton = node("button", "Применить");
    submitButton.type = "submit";
    form.append(submitButton);
    const current = Number(filters.get("page")) || 1;
    const navigation = node("div", null, "cabinet-pages");
    for (const [page, label, visible] of [[current - 1, "Назад", current > 1], [current + 1, "Дальше", more]]) {
      if (!visible) continue;
      const query = new URLSearchParams(filters);
      query.set("section", section);
      query.set("page", page);
      navigation.append(cabinetLink(label, base + "?" + query));
    }
    el(target).replaceChildren(form, navigation);
  }

  async function removeCabinetHomework(task, control) {
    if (!confirmHomeworkDeletion(task)) return;
    feedback("teacher-homework-error", "");
    control.disabled = true;
    try {
      await api("/api/students/homework/" + task.id + "/delete", {});
      await teacherPortal("homework");
    } catch (error) {
      feedback("teacher-homework-error", message(error));
    } finally {
      control.disabled = false;
    }
  }

  function scheduleRow(entry) {
    const item = node("article", null, "school-entry schedule-entry");
    const content = node("div");
    const head = node("div", null, "schedule-head");
    const when = node("time", formatScheduleTime(entry), "schedule-time");
    when.dateTime = new Date(entry.occurs_at * 1000).toISOString();
    head.append(node("strong", entry.student_name), when);
    if (entry.weekday != null) {
      head.append(node("span", "Еженедельно · " + weekdayShort[entry.weekday], "schedule-badge"));
    }
    head.append(node("small", entry.duration_minutes + " мин", "schedule-duration"));
    content.append(head);
    if (entry.topic) content.append(node("p", entry.topic, "schedule-topic"));
    if (entry.board_title) content.append(node("small", "Доска: " + entry.board_title, "schedule-board"));
    if (entry.note) content.append(node("small", entry.note, "schedule-note"));
    const controls = node("div", null, "school-task-actions");
    const startBtn = button(entry.lesson ? "Открыть урок" : "Начать урок", () => startScheduledLesson(entry, startBtn));
    startBtn.classList.add("primary");
    const editBtn = button("Изменить", () => void openScheduleDialog(entry));
    const removeBtn = button("Удалить", () => void deleteScheduledLesson(entry, removeBtn));
    controls.append(startBtn, editBtn, removeBtn);
    item.append(content, controls);
    return item;
  }

  async function startScheduledLesson(entry, control) {
    feedback("schedule-error", "");
    control.disabled = true;
    try {
      const { id } = await api("/api/teacher/schedule/" + entry.id + "/start", { occurs_at: entry.occurs_at });
      location.assign("/board/" + id + "?lesson=1");
    } catch (error) {
      feedback("schedule-error", message(error));
      control.disabled = false;
    }
  }

  async function deleteScheduledLesson(entry, control) {
    if (!window.confirm("Удалить занятие из расписания? Созданные уроки сохранятся.")) return;
    feedback("schedule-error", "");
    control.disabled = true;
    try {
      await api("/api/teacher/schedule/" + entry.id + "/delete", {});
      await teacherPortal("today");
    } catch (error) {
      feedback("schedule-error", message(error));
      control.disabled = false;
    }
  }

  function syncScheduleKind() {
    const weekly = el("schedule-kind").value === "weekly";
    show("schedule-dated-fields", !weekly);
    show("schedule-weekly-fields", weekly);
    el("schedule-starts-at").required = !weekly;
    el("schedule-weekday").required = weekly;
    el("schedule-time").required = weekly;
  }

  async function loadScheduleBoards(studentId, entry = null) {
    const select = el("schedule-board");
    const token = ++scheduleBoardRequest;
    const selectedBoard = entry?.board || "";
    select.replaceChildren(new Option("Автоматически (последняя или новая доска)", ""));
    if (selectedBoard) {
      select.append(new Option(entry.board_title || "Ранее выбранная доска недоступна", selectedBoard));
      select.value = selectedBoard;
    }
    select.disabled = Boolean(studentId);
    if (!studentId) return;
    try {
      const { boards } = await api("/api/students/" + studentId + "/homework-boards");
      if (token !== scheduleBoardRequest || !el("schedule-dialog").open) return;
      for (const board of boards) {
        if (board.id === selectedBoard) continue;
        select.append(new Option(board.title, board.id));
      }
    } catch (error) {
      if (token === scheduleBoardRequest && el("schedule-dialog").open) feedback("schedule-form-error", message(error));
    } finally {
      if (token === scheduleBoardRequest) select.disabled = false;
    }
  }

  async function openScheduleDialog(entry = null) {
    const token = ++scheduleBoardRequest;
    scheduleEditing = entry;
    el("schedule-dialog-title").textContent = entry ? "Изменить занятие" : "Новое занятие в расписании";
    feedback("schedule-form-error", "");
    feedback("schedule-error", "");
    const studentSelect = el("schedule-student");
    studentSelect.replaceChildren(new Option("Выберите ученика", ""));
    el("schedule-board").replaceChildren(new Option("Автоматически (последняя или новая доска)", ""));
    const nowSec = Math.floor(Date.now() / 1000);
    const defaultStart = Math.ceil((nowSec + 1800) / 3600) * 3600;
    const isWeekly = Boolean(entry && entry.starts_at == null);
    el("schedule-kind").value = isWeekly ? "weekly" : "dated";
    el("schedule-starts-at").value = entry?.starts_at != null ? moscowLocalInput(entry.starts_at) : moscowLocalInput(defaultStart);
    const moscowNow = new Date((nowSec + MOSCOW_OFFSET_SEC) * 1000);
    const todayIso = moscowNow.getUTCDay() || 7;
    el("schedule-weekday").value = String(entry?.weekday || todayIso);
    el("schedule-time").value = entry?.time || "16:00";
    el("schedule-duration").value = String(entry?.duration_minutes || 60);
    el("schedule-topic").value = entry?.topic || "";
    el("schedule-note").value = entry?.note || "";
    syncScheduleKind();
    el("schedule-dialog").showModal();
    try {
      const { students } = await api("/api/students");
      if (!el("schedule-dialog").open || token !== scheduleBoardRequest) return;
      for (const student of students) {
        studentSelect.append(new Option(student.name + " (" + student.username + ")", student.id));
      }
      if (!students.length) {
        feedback("schedule-form-error", "Добавьте ученика во вкладке «Ученики».");
        return;
      }
      if (entry && students.some(student => student.id === entry.student)) {
        studentSelect.value = entry.student;
      } else if (!entry && students.length === 1) {
        studentSelect.value = students[0].id;
      }
      if (studentSelect.value) {
        await loadScheduleBoards(studentSelect.value, entry);
      }
    } catch (error) {
      if (token === scheduleBoardRequest && el("schedule-dialog").open) feedback("schedule-form-error", message(error));
    }
  }

  el("schedule-new").onclick = () => void openScheduleDialog(null);
  el("schedule-kind").onchange = syncScheduleKind;
  el("schedule-student").onchange = () => void loadScheduleBoards(el("schedule-student").value);

  submit("schedule-form", "schedule-form-error", async () => {
    const student = el("schedule-student").value;
    if (!student) {
      throw Object.assign(new Error("Выберите действующего ученика."), { status: 400 });
    }
    const weekly = el("schedule-kind").value === "weekly";
    const duration = Number(el("schedule-duration").value);
    const payload = {
      student,
      board: el("schedule-board").value || null,
      duration_minutes: Number.isInteger(duration) ? duration : 0,
      topic: el("schedule-topic").value.trim(),
      note: el("schedule-note").value.trim(),
    };
    if (weekly) {
      payload.weekday = Number(el("schedule-weekday").value);
      payload.time = el("schedule-time").value;
    } else {
      const startsAt = parseMoscowInput(el("schedule-starts-at").value);
      if (!Number.isFinite(startsAt)) {
        throw Object.assign(new Error("Укажите корректную дату и время занятия."), { status: 400 });
      }
      payload.starts_at = startsAt;
    }
    const url = scheduleEditing ? "/api/teacher/schedule/" + scheduleEditing.id : "/api/teacher/schedule";
    await api(url, payload);
    el("schedule-dialog").close();
    await teacherPortal("today");
  });

  async function teacherPortal(section, { rethrow = false } = {}) {
    try {
      if (section === "self-study") {
        const data = await api("/api/teacher/self-study");
        showTeacher("self-study");
        showSelfStudy(data, api);
        return;
      }
      const data = await cabinet(true, section, filterValues());
      showTeacher(section);
      show("teacher-homework-new", section === "homework");
      if (section === "profile") {
        showCourse(data, api);
      } else if (section === "today") {
        recentPanel("teacher-recent", data.recent, true);
        feedback("schedule-error", "");
        rows("teacher-schedule", (data.schedule || []).map(scheduleRow), "Занятий в расписании пока нет.");
        rows("teacher-progress", (data.students || []).map(student => {
          const record = node("article", null, "school-entry progress-entry");
          const content = node("div");
          content.append(node("strong", student.name));
          if (student.subject) content.append(node("small", student.subject));
          content.append(renderProgressBlock(student.progress));
          const controls = node("div", null, "school-task-actions");
          controls.append(button("Карточка", () =>
            openProfile(student.id, error => feedback("teacher-error", error), () => teacherPortal("today"), student)));
          record.append(content, controls);
          return record;
        }), "Учеников пока нет.");
        const current = Number(filters.get("page")) || 1;
        const nav = [];
        for (const [page, label, visible] of [[current - 1, "Назад", current > 1], [current + 1, "Дальше", Boolean(data.students_more)]]) {
          if (!visible) continue;
          const query = new URLSearchParams(filters);
          query.set("section", "today");
          query.set("page", page);
          nav.push(cabinetLink(label, "/teacher?" + query));
        }
        el("teacher-progress-pages").replaceChildren(...nav);
        rows("teacher-upcoming", upcomingRows(data, true, teacherFiles), "Нет актуальных заданий.");
        rows("teacher-resets", data.resets.map(student => {
          const record = node("article", null, "school-entry");
          record.append(node("strong", student.name), resetControls(student, "reset-error"));
          return record;
        }), "Новых запросов нет.");
      } else if (section === "lessons") {
        el("teacher-list-title").textContent = "Занятия ученика";
        listFilters("teacher-homework-filters", section, [["q", "Тема или дата"], ["person", "Ученик"]], data.more);
        rows("teacher-homework-list", data.items.map(item => lessonRow(item, true)), "Занятий по этим условиям нет.");
      } else if (section === "homework") {
        el("teacher-list-title").textContent = "Домашние задания";
        listFilters("teacher-homework-filters", section, [["q", "Тема, описание или файл"], ["person", "Ученик"], ["due", "Срок", "date"], ["status", "Статус", "select"]], data.more);
        rows("teacher-homework-list", data.items.map(task => homeworkRow(task, {
          link: true, teacher: true, files: teacherFiles, remove: removeCabinetHomework,
        })), "Заданий по этим условиям нет.");
      }
    } catch (error) {
      if (rethrow) throw error;
      showTeacherError(error);
    }
  }

  async function portal({ rethrow = false } = {}) {
    try {
      const requested = filters.get("section");
      const section = ["lessons", "boards", "homework", "profile", "plan"].includes(requested) ? requested : "today";
      const data = await cabinet(false, section, filterValues());
      const { student, channels } = data;
      localStorage.setItem("desk-student", student.id);
      show("entrance", false);
      show("student-portal");
      selectNav("student-portal", section === "boards" ? "lessons" : section);
      el("portal-name").textContent = student.name;
      el("portal-username").textContent = student.username;
      feedback("student-cabinet-error", "");
      show("student-plan", section === "plan");
      if (section === "plan") renderPlan(el("student-plan"), data.plan);
      show("student-recent", section === "today");
      show("student-homework", section === "today" || section === "homework");
      show("student-profile", section === "profile");
      show("student-lessons", section === "lessons" || section === "boards");
      show("student-lessons-history", section === "lessons");
      show("student-homework-filters", section === "homework");
      if (section === "today") recentPanel("student-recent", data.recent, false);
      if (section === "today" || section === "homework") {
        if (section === "homework") listFilters("student-homework-filters", section, [["q", "Тема, описание или файл"], ["status", "Статус", "select"]], data.more);
        rows("portal-homework", section === "today" ? upcomingRows(data, false, studentFiles)
          : data.items.map(task => homeworkRow(task, { link: true, files: studentFiles })), "Заданий пока нет.");
      }
      if (section === "lessons" || section === "boards") {
        if (section === "lessons") {
          listFilters("student-lessons-filters", "lessons", [["q", "Тема или дата"]], data.more);
          rows("student-lesson-list", data.items.map(record => lessonRow(record, false)), "Отдельных занятий пока нет.");
        }
        const boards = section === "boards" ? data : await cabinet(false, "boards");
        if (section === "boards") listFilters("student-board-filters", "boards", [["q", "Название доски"]], data.more);
        else el("student-board-filters").replaceChildren(cabinetLink("Все доски", "/student?section=boards"));
        rows("portal-boards", boards.items.map(board => {
          const card = node("article", null, "school-entry");
          card.append(cabinetLink(board.title, "/student/board/" + board.id), dateNode(board.updated));
          return card;
        }), "Здесь появятся доски, которые откроет преподаватель.");
      }
      if (section !== "profile") return;
      selectedChannel = student.reminder_channel;
      const channel = el("reminder-channel");
      for (const option of channel.options) {
        option.disabled = option.value !== "off" && !channels[option.value];
      }
      channel.value = selectedChannel;
      const phone = selectedChannel === "whatsapp" ? student.whatsapp_phone : student.phone;
      el("phone-status").textContent = selectedChannel === "off" ? "Напоминания отключены."
        : selectedChannel === "telegram" ? "Telegram подключён"
          : phone ? "Подтверждён " + phone : "Подтвердите номер.";
      el("phone-number").value = phone || "";
      show("phone-start", (selectedChannel === "sms" || selectedChannel === "whatsapp") && channels[selectedChannel]);
      show("phone-remove", selectedChannel === "sms" && Boolean(phone));
      show("phone-confirm", false);
      show("telegram-link", false);
      show("telegram-refresh", false);
      feedback("portal-error", "");
    } catch (error) {
      if (rethrow) throw error;
      if (error.status === 401) requireStudent();
      else entrance("Кабинет недоступен", message(error), false, true);
    }
  }

  el("reminder-channel").onchange = async (event) => {
    const control = event.target;
    selectedChannel = control.value;
    control.disabled = true;
    feedback("portal-error", "");
    show("phone-confirm", false);
    show("phone-start", false);
    show("phone-remove", false);
    show("telegram-link", false);
    show("telegram-refresh", false);
    try {
      const result = await api("/api/student/notifications", { channel: selectedChannel });
      if (result.link) {
        el("telegram-link").href = result.link;
        show("telegram-link");
        show("telegram-refresh");
        el("phone-status").textContent = "Откройте бота и нажмите «Запустить».";
      } else if (result.verification) {
        el("phone-number").value = "";
        show("phone-start");
        el("phone-status").textContent = "Подтвердите номер для " + channelNames[selectedChannel] + ".";
      } else {
        await portal();
      }
    } catch (error) {
      feedback("portal-error", message(error));
    } finally {
      control.disabled = false;
    }
  };
  el("telegram-refresh").onclick = async () => {
    try {
      const { student } = await api("/api/student");
      if (student.telegram_linked) await portal();
      else el("phone-status").textContent = "Ожидаем подтверждения от бота.";
    } catch (error) {
      feedback("portal-error", message(error));
    }
  };

  submit("phone-start", "portal-error", async () => {
    await api("/api/student/phone/start", { phone: el("phone-number").value, channel: selectedChannel });
    el("phone-status").textContent = "Введите код из сообщения. Он действует 10 минут.";
    el("phone-code").value = "";
    show("phone-confirm");
    el("phone-code").focus();
  });
  submit("phone-confirm", "portal-error", async () => {
    await api("/api/student/phone/confirm", { code: el("phone-code").value });
    await portal();
  });
  el("phone-remove").onclick = async () => {
    try {
      await api("/api/student/phone/remove", {});
      await portal();
    } catch (error) {
      feedback("portal-error", message(error));
    }
  };

  function showEnrollment(student, token) {
    el("enrollment-note").textContent = "Передайте ученику логин " + student.username +
      " и одноразовую ссылку. Она действует три дня.";
    el("enrollment-url").value = location.origin + "/student/register#" + token;
    feedback("enrollment-feedback", "");
    el("enrollment-dialog").showModal();
  }

  function resetControls(student, errorId = "roster-error") {
    const controls = node("div", null, "school-task-actions");
    const decide = async (action) => {
      for (const control of controls.querySelectorAll("button")) control.disabled = true;
      feedback(errorId, "");
      try {
        const { token } = await api("/api/students/password-resets/" + student.password_reset, { action });
        controls.remove();
        if (token) showEnrollment(student, token);
      } catch (error) {
        if (error.status === 404) controls.remove();
        else for (const control of controls.querySelectorAll("button")) control.disabled = false;
        feedback(errorId, message(error));
      }
    };
    controls.append(node("strong", "Запрос на сброс пароля"),
      button("Подтвердить", () => decide("approve")), button("Отклонить", () => decide("reject")));
    return controls;
  }

  function invitationButton(student, errorId) {
    const invitation = button(student.active ? "Ссылка для смены пароля" : "Выдать ссылку", async () => {
      invitation.disabled = true;
      feedback(errorId, "");
      try {
        const { token } = await api("/api/students/" + student.id + "/enrollment", {});
        showEnrollment(student, token);
      } catch (error) {
        feedback(errorId, message(error));
      } finally {
        invitation.disabled = false;
      }
    });
    return invitation;
  }

  async function roster() {
    try {
      const { items: students, more } = await cabinet(true, "students", filterValues());
      showTeacher("students");
      listFilters("roster-filters", "students", [["q", "Имя или логин"], ["subject", "Предмет"]], more);
      show("roster-empty", !students.length);
      feedback("roster-error", "");
      el("roster-list").replaceChildren(...students.map((student) => {
        const record = node("article", null, "school-entry roster-entry");
        const content = node("div");
        content.append(node("strong", student.name), node("small", student.username +
          (student.active ? " · Аккаунт активен" : " · Ожидает регистрации")));
        if (student.subject) content.append(node("small", student.subject));
        content.append(renderProgressBlock(student.progress));
        const actions = node("div", null, "school-task-actions");
        const invitation = invitationButton(student, "roster-error");
        actions.append(button("Карточка", () =>
          openProfile(student.id, (error) => feedback("roster-error", error), roster, student)), invitation);
        if (student.recent_board) actions.append(cabinetLink("Начать занятие", "/board/" + student.recent_board, "cabinet-link"));
        else actions.append(button("Начать занятие", () => createBoard(student)));
        record.append(content, actions);
        if (student.password_reset) record.append(resetControls(student));
        return record;
      }));
    } catch (error) {
      if (error.status === 401) {
        localStorage.removeItem("desk-teacher-session");
        entrance("Доска для уроков", "Войдите, чтобы открыть список учеников.", true);
      } else {
        entrance("Список учеников недоступен", message(error), false, true);
      }
    }
  }

  el("new-student").onclick = () => {
    el("student-create-form").reset();
    feedback("student-create-error", "");
    el("student-editor").showModal();
  };
  submit("student-create-form", "student-create-error", async () => {
    await api("/api/students", {
      name: el("student-name").value.trim(),
      username: el("student-username").value.trim().toLowerCase(),
    });
    el("student-editor").close();
    await roster();
  });

  el("enrollment-copy").onclick = async () => {
    try {
      await navigator.clipboard.writeText(el("enrollment-url").value);
      feedback("enrollment-feedback", "Ссылка скопирована.");
    } catch {
      el("enrollment-url").select();
      feedback("enrollment-feedback", "Ссылка выделена. Скопируйте её вручную.");
    }
  };

  async function editNotes(board, report) {
    try {
      const data = await boardApi(board.id, "notes");
      notes = { id: board.id, revision: data.revision };
      el("notes-board").textContent = board.title;
      el("notes-text").value = data.text;
      feedback("notes-error", "");
      el("notes-dialog").showModal();
      el("notes-text").focus();
    } catch (error) {
      report(message(error));
    }
  }

  submit("notes-form", "notes-error", async () => {
    await boardApi(notes.id, "notes", { text: el("notes-text").value, revision: notes.revision });
    el("notes-dialog").close();
  });

  function updateAssignmentWarning() {
    if (!assignment) return;
    const selected = el("assignment-student").value;
    const changed = Boolean(assignment.initialStudent) && selected !== assignment.initialStudent;
    const warn = changed && assignment.activeLinkCount > 0;
    show("assignment-guest-warning", warn);
    if (warn) {
      el("assignment-guest-warning-text").textContent = assignment.activeLinkCount === 1
        ? "На этой доске действует гостевая ссылка — она продолжит открывать доску и её занятия, даже после смены или снятия ученика."
        : `На этой доске действуют гостевые ссылки (${assignment.activeLinkCount}) — они продолжат открывать доску и её занятия, даже после смены или снятия ученика.`;
    } else {
      el("assignment-revoke-links").checked = false;
    }
  }

  el("assignment-student").onchange = updateAssignmentWarning;

  async function assign(id, report, onSaved) {
    try {
      const { students, student, activeLinkCount = 0 } = await boardApi(id, "assignment");
      assignment = { id, initialStudent: student?.id || "", activeLinkCount, onSaved };
      const option = (name, value) => {
        const item = node("option", name);
        item.value = value;
        return item;
      };
      el("assignment-student").replaceChildren(option("Без назначения", ""), ...students.map((record) =>
        option(record.name + " (" + record.username + ")", record.id)));
      if (student?.archived) el("assignment-student").append(option(student.name + " · Архив", student.id));
      el("assignment-student").value = assignment.initialStudent;
      el("assignment-revoke-links").checked = false;
      updateAssignmentWarning();
      show("assignment-profile", Boolean(student));
      el("assignment-profile").onclick = () => {
        el("assignment-dialog").close();
        void openProfile(student.id, report);
      };
      feedback("assignment-error", "");
      el("assignment-dialog").showModal();
    } catch (error) {
      report(message(error));
    }
  }

  submit("assignment-form", "assignment-error", async () => {
    const revokeGuestLinks = !el("assignment-guest-warning").hidden && el("assignment-revoke-links").checked;
    const result = await boardApi(assignment.id, "assignment", {
      student: el("assignment-student").value || null,
      revokeGuestLinks,
    });
    el("assignment-dialog").close();
    assignment.onSaved?.(result);
  });

  const homeworkStudent = el("homework-target-student");
  const homeworkBoard = el("homework-target-board");
  const homeworkLesson = el("homework-target-lesson");
  const homeworkTargets = el("homework-targets");
  const homeworkDialog = el("homework-dialog");
  const homeworkInitialDrop = el("homework-initial-drop");
  const homeworkInitialPicker = el("homework-initial-file");
  const homeworkInitialLimits = el("homework-initial-limits");
  const homeworkFormReplacePicker = el("homework-form-replace-picker");
  let homeworkLimits = DEFAULT_HOMEWORK_LIMITS;
  let homeworkReplaceTarget = null;
  const homeworkQueue = createUploadQueue({
    list: el("homework-initial-queue"),
    onRetry: item => retryHomeworkFormItem(item),
    onRemove: item => {
      if (homework?.busy) return;
      homeworkQueue.remove(item.id);
      renderHomeworkFormFiles();
    },
  });

  homeworkDialog.oncancel = event => {
    if (homework?.busy) event.preventDefault();
  };
  homeworkDialog.onclose = () => {
    if (!homework?.dirty) return;
    homework.dirty = false;
    if (homework.cabinet) {
      Promise.resolve(teacherPortal("homework", { rethrow: false })).catch(() => {});
    }
  };

  function homeworkFilesPath(taskId) {
    return "/api/students/homework/" + taskId + "/files";
  }

  function renderHomeworkFormFiles() {
    homeworkInitialLimits.textContent = formatLimitsHint(homeworkLimits, { student: false });
    const uploaded = homework?.uploadedFiles || [];
    const wrap = el("homework-form-materials-wrap");
    const list = el("homework-form-uploaded");
    const locked = Boolean(homework?.busy);
    wrap.hidden = !uploaded.length;
    if (uploaded.length) {
      const base = homeworkFilesPath(homework.task);
      list.replaceChildren(...uploaded.map(file => {
        const row = node("li");
        const download = node("a", "Скачать");
        download.href = base + "/" + file.id;
        download.setAttribute("aria-label", "Скачать " + file.name);
        const replace = button("Заменить", () => {
          if (homework?.busy) return;
          homeworkReplaceTarget = file;
          homeworkFormReplacePicker.value = "";
          homeworkFormReplacePicker.click();
        });
        replace.disabled = locked;
        replace.setAttribute("aria-label", "Заменить " + file.name);
        const remove = button("Убрать", () => void removeHomeworkFormFile(file));
        remove.disabled = locked;
        remove.setAttribute("aria-label", "Убрать " + file.name);
        row.append(
          node("span", file.name),
          node("small", Math.max(1, Math.ceil(file.size / 1024)) + " КБ"),
          download,
          replace,
          remove,
        );
        return row;
      }));
    } else {
      list.replaceChildren();
    }
    homeworkInitialDrop.hidden = uploaded.length >= homeworkLimits.maxDocuments;
    homeworkInitialPicker.disabled = locked;
    el("homework-new").disabled = locked;
    for (const btn of el("homework-list").querySelectorAll("button")) {
      btn.disabled = locked;
    }
    const closeBtn = homeworkDialog.querySelector('button[data-close="homework-dialog"]');
    if (closeBtn) closeBtn.disabled = locked;
    if (homework?.cabinet) {
      homeworkTargets.disabled = locked || Boolean(homework.saved || homework.probeSaved);
    }
    homeworkQueue.render(locked);
  }

  function applyUploadedMaterial(editor, uploaded, replaceId = null) {
    if (!editor || !uploaded?.id) return;
    const files = [...(editor.uploadedFiles || [])];
    if (replaceId) {
      const idx = files.findIndex(entry => entry.id === replaceId);
      if (idx >= 0) files.splice(idx, 1, uploaded);
      else if (!files.some(entry => entry.id === uploaded.id)) files.push(uploaded);
    } else {
      const idx = files.findIndex(entry => entry.id === uploaded.id);
      if (idx >= 0) files.splice(idx, 1, uploaded);
      else files.push(uploaded);
    }
    editor.uploadedFiles = files;
  }

  async function loadHomeworkLimits(editor) {
    try {
      const raw = await api("/api/students/homework-limits");
      if (homework !== editor || !homeworkDialog.open) return;
      homeworkLimits = normalizeLimits(raw);
      renderHomeworkFormFiles();
    } catch {
      // Fall back to default limits if request fails.
    }
  }

  async function syncHomeworkFormMaterials(editor, taskId) {
    const meta = await api(homeworkFilesPath(taskId));
    if (homework !== editor || editor.task !== taskId || !homeworkDialog.open) return new Set();
    editor.uploadedFiles = meta.files || [];
    if (meta.limits) homeworkLimits = normalizeLimits(meta.limits);
    const reconciled = homeworkQueue.reconcile(editor.uploadedFiles);
    if (reconciled.size) {
      editor.dirty = true;
      homeworkQueue.clearDone();
    }
    renderHomeworkFormFiles();
    return reconciled;
  }

  async function removeHomeworkFormFile(file) {
    const editor = homework;
    if (!editor?.saved || editor.busy) return;
    const taskId = editor.task;
    feedback("homework-error", "");
    editor.busy = true;
    renderHomeworkFormFiles();
    try {
      await api(homeworkFilesPath(taskId) + "/" + file.id + "?remove", {});
      editor.dirty = true;
      await syncHomeworkFormMaterials(editor, taskId);
    } catch (error) {
      feedback("homework-error", message(error));
    } finally {
      if (homework === editor) {
        editor.busy = false;
        renderHomeworkFormFiles();
      }
    }
  }

  async function uploadHomeworkFormItems(editor, taskId, itemsToRun, { isReplace = false, skipSync = false } = {}) {
    const base = homeworkFilesPath(taskId);
    const status = el("homework-initial-status");
    let succeeded = 0;
    let failed = 0;
    if (itemsToRun.some(item => item.status === "error")) {
      try {
        const preReconciled = await syncHomeworkFormMaterials(editor, taskId);
        for (const item of itemsToRun) {
          if (preReconciled.has(item.id)) succeeded += 1;
        }
      } catch {
        // Keep current state if refresh fails transiently.
      }
    }
    const localReconciled = homeworkQueue.reconcile(editor.uploadedFiles);
    if (localReconciled.size) {
      editor.dirty = true;
      homeworkQueue.clearDone();
      for (const item of itemsToRun) {
        if (localReconciled.has(item.id)) succeeded += 1;
      }
    }
    let count = (editor.uploadedFiles || []).length;
    for (const item of itemsToRun) {
      if (homework !== editor || editor.task !== taskId) break;
      if (item.status === "done") continue;
      const validationError = validateUploadFile(item.file, homeworkLimits);
      if (validationError) {
        item.status = "error";
        item.error = validationError;
        failed += 1;
        homeworkQueue.render(true);
        continue;
      }
      const delta = item.replaceId ? 0 : 1;
      if (count + delta > homeworkLimits.maxDocuments) {
        item.status = "error";
        item.error = documentLimitError(false, homeworkLimits.maxDocuments);
        failed += 1;
        homeworkQueue.render(true);
        continue;
      }
      item.status = "uploading";
      item.progress = 0;
      item.error = "";
      homeworkQueue.render(true);
      try {
        const uploaded = await uploadHomeworkFile(base, item, {}, percent => {
          item.progress = percent;
          status.textContent = item.name + " · " + percent + "%";
          homeworkQueue.render(true);
        });
        applyUploadedMaterial(editor, uploaded, item.replaceId || null);
        item.status = "done";
        item.progress = 100;
        count += delta;
        succeeded += 1;
        editor.dirty = true;
        renderHomeworkFormFiles();
      } catch (error) {
        item.status = "error";
        item.error = message(error);
        failed += 1;
        homeworkQueue.render(true);
      }
    }
    if (!skipSync) {
      try {
        const postReconciled = await syncHomeworkFormMaterials(editor, taskId);
        for (const item of itemsToRun) {
          if (postReconciled.has(item.id)) {
            failed = Math.max(0, failed - 1);
            succeeded += 1;
          }
        }
      } catch {
        // Keep current state if refresh fails transiently.
      }
      homeworkQueue.clearDone();
    }
    if (!failed && succeeded && isReplace) {
      status.textContent = "Файл заменён.";
    } else if (!failed && succeeded) {
      status.textContent = "Файлы сохранены.";
    } else {
      status.textContent = "";
    }
    return { succeeded, failed };
  }

  async function runHomeworkFormItemAction(itemsToRun, { isReplace = false } = {}) {
    const editor = homework;
    if (!editor?.saved || editor.busy) return;
    const taskId = editor.task;
    feedback("homework-error", "");
    editor.busy = true;
    const submitButtons = [...el("homework-form").querySelectorAll('button[type="submit"]')];
    submitButtons.forEach(btn => { btn.disabled = true; });
    renderHomeworkFormFiles();
    try {
      await uploadHomeworkFormItems(editor, taskId, itemsToRun, { isReplace });
    } finally {
      submitButtons.forEach(btn => { btn.disabled = false; });
      if (homework === editor) {
        editor.busy = false;
        renderHomeworkFormFiles();
      }
    }
  }

  function retryHomeworkFormItem(item) {
    const editor = homework;
    if (!editor || editor.busy) return;
    if (editor.saved) {
      void runHomeworkFormItemAction([item], { isReplace: Boolean(item.replaceId) });
    } else {
      el("homework-form").requestSubmit();
    }
  }

  function enqueueHomeworkFormFiles(files) {
    const editor = homework;
    const selected = [...files];
    if (!editor || editor.busy || !selected.length || homeworkInitialDrop.hidden) return;
    feedback("homework-error", "");
    homeworkQueue.enqueue(selected);
    renderHomeworkFormFiles();
  }

  bindDropzone(
    homeworkInitialDrop,
    enqueueHomeworkFormFiles,
    () => Boolean(homework && !homework.busy && !homeworkInitialDrop.hidden),
  );
  homeworkInitialPicker.onchange = () => {
    enqueueHomeworkFormFiles(homeworkInitialPicker.files);
    homeworkInitialPicker.value = "";
  };
  homeworkFormReplacePicker.onchange = () => {
    const target = homeworkReplaceTarget;
    const file = homeworkFormReplacePicker.files[0];
    homeworkReplaceTarget = null;
    homeworkFormReplacePicker.value = "";
    if (!target || !file || !homework?.saved || homework.busy) return;
    const queued = homeworkQueue.enqueue([file], { replaceId: target.id, replaceName: target.name });
    void runHomeworkFormItemAction(queued, { isReplace: true });
  };

  function resetHomeworkOptions(select, placeholder) {
    select.replaceChildren(new Option(placeholder, ""));
    select.disabled = true;
  }

  function currentHomeworkTargets(editor, request) {
    return homework === editor && el("homework-dialog").open && editor.targetRequest === request;
  }

  async function loadHomeworkTarget(select, request, makeOptions, emptyMessage, single = false) {
    const editor = homework;
    editor.targetRequest = request;
    feedback("homework-target-status", "Загрузка…");
    feedback("homework-error", "");
    try {
      const options = makeOptions(await request);
      if (!currentHomeworkTargets(editor, request)) return;
      select.append(...options);
      select.disabled = options.length === 0;
      if (single && options.length === 1) select.selectedIndex = 1;
      feedback("homework-target-status", options.length ? "" : emptyMessage);
    } catch (error) {
      if (!currentHomeworkTargets(editor, request)) return;
      feedback("homework-target-status", "");
      feedback("homework-error", message(error));
    } finally {
      if (editor.targetRequest === request) editor.targetRequest = null;
    }
  }

  async function loadHomeworkLessons() {
    resetHomeworkOptions(homeworkLesson, "К доске целиком");
    homework.targetRequest = null;
    feedback("homework-target-status", "");
    feedback("homework-error", "");
    if (!homeworkBoard.value) return;

    await loadHomeworkTarget(homeworkLesson, boardApi(homeworkBoard.value, "lessons"),
      ({ root, lessons }) => lessons.filter(lesson => lesson.id !== root).map(lesson => {
        const day = lesson.day ? new Date(lesson.day + "T12:00").toLocaleDateString("ru-RU") : "";
        return new Option(day ? lesson.title + " · " + day : lesson.title, lesson.id);
      }), "");
  }

  async function loadHomeworkBoards() {
    const editor = homework;
    resetHomeworkOptions(homeworkBoard, "Выберите доску");
    resetHomeworkOptions(homeworkLesson, "К доске целиком");
    editor.targetRequest = null;
    feedback("homework-target-status", "");
    feedback("homework-error", "");
    const student = homeworkStudent.value;
    if (!student) return;

    await loadHomeworkTarget(homeworkBoard, api("/api/students/" + student + "/homework-boards"),
      ({ boards }) => boards.map(board => new Option(board.title, board.id)),
      "У ученика пока нет назначенной доски. Откройте «Мои доски», чтобы назначить её.", true);
    if (homework === editor && el("homework-dialog").open && homeworkStudent.value === student
        && homeworkBoard.value && !editor.targetRequest) await loadHomeworkLessons();
  }

  el("teacher-homework-new").onclick = async () => {
    if (homework?.busy) return;
    const editor = { cabinet: true };
    homework = editor;
    feedback("teacher-homework-status", "");
    feedback("homework-error", "");
    show("homework-list", false);
    show("homework-assignee", false);
    show("homework-new", false);
    show("homework-targets");
    homeworkTargets.disabled = false;
    resetHomeworkOptions(homeworkStudent, "Выберите ученика");
    resetHomeworkOptions(homeworkBoard, "Выберите доску");
    resetHomeworkOptions(homeworkLesson, "К доске целиком");
    editHomework();
    el("homework-dialog").showModal();

    await loadHomeworkTarget(homeworkStudent, api("/api/students"),
      ({ students }) => students.map(student => new Option(student.name + " (" + student.username + ")", student.id)),
      "Добавьте ученика во вкладке «Ученики».", true);
    if (homework !== editor || !el("homework-dialog").open || !homeworkStudent.value) return;
    await loadHomeworkBoards();
  };
  homeworkStudent.onchange = loadHomeworkBoards;
  homeworkBoard.onchange = loadHomeworkLessons;

  function editHomework(task) {
    const editor = homework;
    if (!editor || editor.busy) return;
    editor.task = task?.id || uid();
    editor.create = !task;
    editor.saved = Boolean(task);
    editor.probeSaved = false;
    editor.uploadedFiles = [];
    editor.busy = false;
    homeworkReplaceTarget = null;
    homeworkQueue.clear();
    homeworkInitialPicker.value = "";
    el("homework-initial-status").textContent = "";
    feedback("homework-error", "");
    el("homework-text").value = task?.text || "";
    el("homework-due").value = task ? localDate(task.due) : "";
    show("homework-form");
    renderHomeworkFormFiles();
    if (task) {
      void syncHomeworkFormMaterials(editor, task.id).catch(() => {});
    } else {
      void loadHomeworkLimits(editor);
    }
    if (!editor.cabinet) el("homework-text").focus();
  }

  async function loadHomework() {
    const { homework: tasks, student } = await boardApi(homework.id, "homework", undefined, homework.readOnly);
    homework.student = student?.id;
    show("homework-new", Boolean(student));
    show("homework-assignee", !homework.readOnly);
    el("homework-assignee").textContent = student ? student.name : "Сначала назначьте ученика на доску.";
    rows("homework-list", tasks.map(task => homeworkRow(task, {
      ...(student ? { edit: editHomework, change: changeHomework, remove: item => changeHomework(item, "delete") } : {}),
      files: item => {
        if (homework?.busy) return;
        return openFiles(item, homework.readOnly, loadHomework);
      },
    })), "Заданий на этой доске пока нет.");
  }

  async function changeHomework(task, action) {
    if (!homework || homework.busy) return;
    if (action === "delete" && !confirmHomeworkDeletion(task)) return;
    try {
      await boardApi(homework.id, "homework", { id: task.id, action, student: homework.student });
      await loadHomework();
    } catch (error) {
      feedback("homework-error", message(error));
    }
  }

  async function openHomework(id, readOnly, report) {
    if (homework?.busy) return;
    homework = { id, readOnly };
    show("homework-list");
    show("homework-targets", false);
    homeworkTargets.disabled = true;
    show("homework-form", false);
    feedback("homework-error", "");
    try {
      await loadHomework();
      el("homework-dialog").showModal();
    } catch (error) {
      report(message(error));
    }
  }

  el("homework-new").onclick = () => editHomework();
  submit("homework-form", "homework-error", async (control) => {
    const due = Math.floor(new Date(el("homework-due").value).getTime() / 1000);
    const text = el("homework-text").value.trim();
    const editor = homework;
    if (!editor || editor.busy) return;
    const taskId = editor.task;
    const student = editor.pinnedStudent || (editor.cabinet ? homeworkStudent.value : editor.student);
    const board = editor.pinnedBoard || (editor.cabinet ? homeworkLesson.value || homeworkBoard.value : editor.id);
    if (editor.targetRequest) {
      throw Object.assign(new Error("Дождитесь загрузки списка."), { status: 400 });
    }
    if (!student || !board) {
      throw Object.assign(new Error("Выберите ученика и доску."), { status: 400 });
    }
    const status = el("homework-initial-status");
    editor.busy = true;
    renderHomeworkFormFiles();

    let hadNetworkError = false;
    try {
      if (homeworkQueue.hasErrors() && (editor.saved || editor.probeSaved)) {
        try {
          const meta = await api(homeworkFilesPath(taskId));
          if (homework === editor && editor.task === taskId && homeworkDialog.open) {
            if (!editor.saved) {
              editor.saved = true;
              editor.create = false;
              editor.dirty = true;
            }
            editor.probeSaved = false;
            editor.uploadedFiles = meta.files || [];
            if (meta.limits) homeworkLimits = normalizeLimits(meta.limits);
          }
        } catch {
          // Ignore 404 (not yet created) or transient refresh failure.
        }
      }
      const preReconciled = homeworkQueue.reconcile(editor.uploadedFiles);
      if (preReconciled.size) editor.dirty = true;
      homeworkQueue.clearDone();

      const pending = homeworkQueue.getItems().filter(item => item.status !== "done");
      let count = (editor.uploadedFiles || []).length;
      const validPending = [];
      for (const item of pending) {
        const validationError = validateUploadFile(item.file, homeworkLimits);
        if (validationError) {
          item.status = "error";
          item.error = validationError;
          continue;
        }
        const delta = item.replaceId ? 0 : 1;
        if (count + delta > homeworkLimits.maxDocuments) {
          item.status = "error";
          item.error = documentLimitError(false, homeworkLimits.maxDocuments);
          continue;
        }
        count += delta;
        item.error = "";
        validPending.push(item);
      }
      homeworkQueue.render(true);

      const data = { id: taskId, create: !editor.saved, student, text, due };
      const useAtomicFileSave = !editor.saved || (!text && !(editor.uploadedFiles || []).length);
      if (!useAtomicFileSave) {
        await boardApi(board, "homework", data);
        editor.dirty = true;
        if (validPending.length) {
          await uploadHomeworkFormItems(editor, taskId, validPending, { skipSync: true });
        }
      } else if (!validPending.length) {
        if (homeworkQueue.hasErrors()) {
          return;
        }
        await boardApi(board, "homework", data);
        editor.saved = true;
        editor.create = false;
        editor.dirty = true;
      } else {
        let metadataSaved = false;
        const firstNewIndex = validPending.findIndex(item => !item.replaceId);
        if (firstNewIndex === -1) {
          await boardApi(board, "homework", data);
          editor.saved = true;
          editor.create = false;
          editor.dirty = true;
          metadataSaved = true;
        }
        const orderedPending = firstNewIndex > 0
          ? [validPending[firstNewIndex], ...validPending.slice(0, firstNewIndex), ...validPending.slice(firstNewIndex + 1)]
          : validPending;
        for (const item of orderedPending) {
          if (homework !== editor || editor.task !== taskId) break;
          item.status = "uploading";
          item.progress = 0;
          item.error = "";
          homeworkQueue.render(true);
          if (!metadataSaved && !item.replaceId) {
            try {
              if (editor.cabinet) {
                editor.pinnedStudent = student;
                editor.pinnedBoard = board;
              }
              await saveHomeworkWithFile(board, data, item.file, item.id, getClientId(), percent => {
                item.progress = percent;
                status.textContent = item.name + " · " + percent + "%";
                homeworkQueue.render(true);
              });
              metadataSaved = true;
              editor.saved = true;
              editor.create = false;
              editor.dirty = true;
              editor.probeSaved = false;
              applyUploadedMaterial(editor, {
                id: item.id, name: (item.file.name || "").trim(), mime: item.file.type || "", size: item.file.size,
              });
              item.status = "done";
              item.progress = 100;
              renderHomeworkFormFiles();
            } catch (error) {
              if (error.status && [413, 415, 507].includes(error.status)) {
                item.status = "error";
                item.error = message(error);
                homeworkQueue.render(true);
                continue;
              }
              if (!error.status) {
                hadNetworkError = true;
                if (!editor.saved) editor.probeSaved = true;
                item.status = "error";
                item.error = message(error);
                homeworkQueue.render(true);
                break;
              }
              if (!editor.saved && !editor.probeSaved) {
                editor.pinnedStudent = null;
                editor.pinnedBoard = null;
              }
              item.status = "pending";
              item.progress = 0;
              homeworkQueue.render(true);
              throw error;
            }
          } else {
            try {
              const uploaded = await uploadHomeworkFile(homeworkFilesPath(taskId), item, {}, percent => {
                item.progress = percent;
                status.textContent = item.name + " · " + percent + "%";
                homeworkQueue.render(true);
              });
              applyUploadedMaterial(editor, uploaded, item.replaceId || null);
              item.status = "done";
              item.progress = 100;
              editor.dirty = true;
              renderHomeworkFormFiles();
            } catch (error) {
              if (!error.status) hadNetworkError = true;
              item.status = "error";
              item.error = message(error);
              homeworkQueue.render(true);
            }
          }
        }
      }
    } finally {
      status.textContent = "";
      if (homework === editor) {
        if (editor.task === taskId && (editor.saved || hadNetworkError)) {
          try {
            const meta = await api(homeworkFilesPath(taskId));
            if (homework === editor && editor.task === taskId && homeworkDialog.open) {
              if (!editor.saved) {
                editor.saved = true;
                editor.create = false;
                editor.dirty = true;
              }
              editor.probeSaved = false;
              editor.uploadedFiles = meta.files || [];
              if (meta.limits) homeworkLimits = normalizeLimits(meta.limits);
              const reconciled = homeworkQueue.reconcile(editor.uploadedFiles);
              if (reconciled.size) editor.dirty = true;
            }
          } catch {
            // Keep existing list if task was not created or metadata reload fails transiently.
          }
        }
        homeworkQueue.clearDone();
        editor.busy = false;
        renderHomeworkFormFiles();
      }
    }

    if (homework !== editor || editor.task !== taskId || !homeworkDialog.open) return;
    if (homeworkQueue.hasErrors() || homeworkQueue.hasPending()) {
      if (editor.saved && !editor.cabinet) {
        await loadHomework().catch(() => {});
      }
      return;
    }
    show("homework-form", false);
    const refresh = editor.cabinet ? options => teacherPortal("homework", options) : loadHomework;
    editor.dirty = false;
    if (editor.cabinet) {
      homeworkDialog.close();
      feedback("teacher-homework-status", "Задание сохранено.");
    }
    await refresh();
    if (control?.id === "homework-save-files") await openFiles({ id: taskId, text }, false, refresh);
  });

  async function profileTab(tab, { rethrow = false } = {}) {
    const selected = profile;
    for (const control of document.querySelectorAll("[data-profile-tab]")) {
      control.setAttribute("aria-pressed", String(control.dataset.profileTab === tab));
    }
    const editable = tab === "overview" || tab === "notes";
    const panel = el("profile-details");
    show("profile-overview-fields", tab === "overview");
    show("profile-notes-fields", tab === "notes");
    show("profile-form", editable);
    show("profile-details-close", !editable);
    show("profile-start", tab === "overview");
    el("profile-dialog").classList.toggle("with-plan", tab === "plan");
    panel.classList.toggle("study-plan", tab === "plan");
    show("profile-details", !editable);
    if (editable) return;
    panel.replaceChildren(node("p", "Загрузка…"));
    const pressed = () => profile === selected &&
      document.querySelector(`[data-profile-tab="${tab}"]`).getAttribute("aria-pressed") === "true";
    try {
      const { items, more, plan } = await cabinet(true, tab, { person: selected.id });
      if (!pressed()) return;
      if (tab === "plan") {
        renderPlan(panel, plan, async data => {
          const saved = await api("/api/students/" + selected.id + "/plan", data);
          if (profile === selected) profile.planDirty = true;
          return saved;
        });
        return;
      }
      panel.replaceChildren(...items.map(item => tab === "homework" ? homeworkRow(item, { link: true, teacher: true, files: task => openFiles(task, false, options => profileTab(tab, options)) }) : lessonRow(item, true)));
      if (!items.length) panel.append(node("p", tab === "homework" ? "Заданий пока нет." : "Отдельных занятий пока нет."));
      if (more) {
        const href = tab === "homework" ? "/teacher?section=homework" : "/teacher?section=lessons";
        panel.append(cabinetLink("Показать все", href + "&person=" + selected.id));
      }
    } catch (error) {
      if (rethrow) throw error;
      if (pressed()) panel.replaceChildren(node("p", message(error), "error"));
    }
  }

  for (const control of document.querySelectorAll("[data-profile-tab]")) {
    control.onclick = () => void profileTab(control.dataset.profileTab);
  }

  async function openProfile(id, report, saved, student = null) {
    try {
      const [current, { recent }] = await Promise.all([
        api("/api/students/" + id + "/profile"), cabinet(true, "today", { person: id }),
      ]);
      const { archived, ...fields } = current;
      profile = { id, saved };
      el("profile-title").textContent = current.name;
      el("profile-start").replaceChildren(archived ? node("p", "Аккаунт удалён. Материалы доступны преподавателю.")
        : recent
        ? cabinetLink("Начать занятие", "/board/" + recent.id, "cabinet-link")
        : button("Начать занятие", () => {
          el("profile-dialog").close();
          createBoard({ id, name: current.name });
        }));
      if (!archived) {
        if (student) el("profile-start").append(invitationButton(student, "profile-error"));
        const archive = button("Удалить ученика", async () => {
          if (!window.confirm("Удалить ученика и отключить его вход и ссылки на доски? История занятий сохранится.")) return;
          archive.disabled = true;
          try {
            await api("/api/students/" + id + "/archive", {});
            el("profile-dialog").close();
            await saved?.();
          } catch (error) {
            feedback("profile-error", message(error));
          } finally {
            archive.disabled = false;
          }
        });
        el("profile-start").append(archive);
      }
      void profileTab("overview");
      for (const [field, value] of Object.entries(fields)) el("profile-" + field).value = value;
      feedback("profile-error", "");
      el("profile-dialog").showModal();
    } catch (error) {
      report(message(error));
    }
  }

  el("profile-dialog").addEventListener("close", () => {
    if (profile?.planDirty) {
      profile.planDirty = false;
      Promise.resolve(profile.saved?.()).catch(() => {});
    }
  });

  submit("profile-form", "profile-error", async () => {
    const fields = ["name", "subject", "level", "goals", "notes"];
    await api("/api/students/" + profile.id + "/profile",
      Object.fromEntries(fields.map((field) => [field, el("profile-" + field).value])));
    el("profile-dialog").close();
    await profile.saved?.();
  });

  async function openLessons({ request, teacher, href, active }, report) {
    try {
      const { lessons: records } = await request("lessons");
      lessons = { request, href };
      rows("lessons-list", records.map((lesson) => {
        const card = node("article", null, "school-entry");
        const link = node("a", lesson.title);
        link.href = href(lesson.id);
        if (lesson.id === active) link.setAttribute("aria-current", "page");
        card.append(link);
        if (lesson.day) card.append(node("small", new Date(lesson.day + "T12:00").toLocaleDateString("ru")));
        return card;
      }), "Занятий пока нет.");
      show("lesson-form", teacher);
      el("lesson-form").reset();
      el("lesson-day").value = localDate(Date.now() / 1000).slice(0, 10);
      feedback("lessons-error", "");
      el("lessons-dialog").showModal();
    } catch (error) {
      report(message(error));
    }
  }

  submit("lesson-form", "lessons-error", async () => {
    const { id } = await lessons.request("lessons", {
      title: el("lesson-title").value, day: el("lesson-day").value,
    });
    location.assign(lessons.href(id));
  });

  for (const control of document.querySelectorAll("button[data-close]")) {
    control.onclick = () => {
      if (control.dataset.close === "homework-dialog" && homework?.busy) return;
      el(control.dataset.close).close();
    };
  }
  return { assign, cabinet, editNotes, filterValues, listFilters, openHomework, openLessons, portal, register, requireStudent, roster, showTeacher, showTeacherError, teacherPortal };
}
