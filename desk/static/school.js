import { uid } from "./canvas.js";

const el = (id) => document.getElementById(id);
const show = (id, visible = true) => { el(id).hidden = !visible; };
const feedback = (id, text) => {
  el(id).textContent = text;
  show(id, Boolean(text));
};
const message = (error) => error.status ? error.message : "Нет связи с сервером.";
const dateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });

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
    const control = event.submitter || event.currentTarget.querySelector('button[type="submit"]');
    control.disabled = true;
    feedback(errorId, "");
    try {
      await action();
    } catch (error) {
      feedback(errorId, message(error));
    } finally {
      control.disabled = false;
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
  if (options.link) {
    const link = node("a", task.title);
    link.href = "/student/board/" + (task.lesson || task.board) + "?lesson=1";
    if (task.day) content.append(node("small", new Date(task.day + "T12:00").toLocaleDateString("ru")));
    content.append(link);
  }
  content.append(node("p", task.text), dateNode(task.due * 1000));
  const expired = task.due * 1000 <= Date.now();
  if (task.completed) content.append(node("small", "Завершено"));
  if (options.edit) {
    content.append(node("small", task.reminder === "pending" && expired ? "Срок прошёл"
      : reminderText[task.reminder]));
  } else if (expired && !task.completed) {
    content.append(node("small", "Срок прошёл"));
  }
  item.append(content);
  if (options.edit) {
    const controls = node("div", null, "school-task-actions");
    controls.append(
      button("Изменить", () => options.edit(task)),
      button(task.completed ? "Возобновить" : "Завершить", () => options.change(task, task.completed ? "reopen" : "complete")),
      button("Удалить", () => options.change(task, "delete")),
    );
    item.append(controls);
  }
  return item;
}

export function setupSchool({ api, getClientId, entrance, teacherSession }) {
  let notes;
  let assignment;
  let homework;
  let profile;
  let lessons;
  let selectedChannel = "off";

  const boardApi = (id, action, payload, student = false) => {
    const headers = { "X-Desk-Client": getClientId() };
    if (student) headers["X-Desk-Role"] = "student";
    return api("/api/boards/" + id + "/" + action, payload, headers);
  };

  function studentEntrance(title, note, register = false) {
    entrance(title, note);
    show(register ? "student-register" : "student-login");
    show("login-switch");
    el("login-switch").textContent = register ? "Вход для ученика" : "Вход для преподавателя";
    el("login-switch").href = register ? "/student" : "/";
    el(register ? "student-new-password" : "student-login-name").focus();
  }

  function requireStudent() {
    localStorage.removeItem("desk-student");
    studentEntrance("Кабинет ученика", "Введите логин, который выдал преподаватель.");
  }

  function register() {
    if (!/^[A-Za-z0-9_-]{43}$/.test(location.hash.slice(1))) {
      entrance("Нужна ссылка для регистрации", "Попросите преподавателя прислать одноразовую ссылку.");
      show("login-switch");
      return;
    }
    studentEntrance("Регистрация ученика", "Придумайте пароль из 12 или более символов.", true);
  }

  submit("student-login", "login-error", async () => {
    await api("/api/student/login", {
      username: el("student-login-name").value.trim().toLowerCase(),
      password: el("student-login-password").value,
    });
    location.reload();
  });
  submit("student-register", "login-error", async () => {
    const password = el("student-new-password").value;
    if (password !== el("student-confirm-password").value) {
      feedback("login-error", "Пароли не совпадают.");
      return;
    }
    await api("/api/student/register", { token: location.hash.slice(1), password });
    location.replace("/student");
  });
  el("student-logout").onclick = async () => {
    try {
      await api("/api/student/logout", {});
      localStorage.removeItem("desk-student");
      requireStudent();
    } catch (error) {
      feedback("portal-error", message(error));
    }
  };

  async function portal() {
    try {
      const { student, boards, homework: tasks, channels } = await api("/api/student");
      localStorage.setItem("desk-student", student.id);
      show("entrance", false);
      show("student-portal");
      el("portal-name").textContent = student.name;
      el("portal-username").textContent = student.username;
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
      rows("portal-homework", tasks.map((task) => homeworkRow(task, { link: true })), "Заданий пока нет.");
      rows("portal-boards", boards.map((board) => {
        const card = node("article", null, "school-entry");
        const link = node("a", board.title);
        link.href = "/student/board/" + board.id;
        card.append(link, dateNode(board.updated));
        return card;
      }), "Здесь появятся доски, которые откроет преподаватель.");
    } catch (error) {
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

  async function roster() {
    try {
      const { students } = await api("/api/students");
      teacherSession();
      show("entrance", false);
      show("dashboard");
      show("board-library", false);
      show("student-roster");
      show("roster-empty", !students.length);
      feedback("roster-error", "");
      el("nav-students").setAttribute("aria-current", "page");
      el("nav-boards").removeAttribute("aria-current");
      el("roster-list").replaceChildren(...students.map((student) => {
        const record = node("article", null, "school-entry");
        const content = node("div");
        content.append(node("strong", student.name), node("small", student.username +
          (student.active ? " · Аккаунт активен" : " · Ожидает регистрации")));
        const invitation = button(student.active ? "Ссылка для смены пароля" : "Выдать ссылку", async () => {
          invitation.disabled = true;
          feedback("roster-error", "");
          try {
            const { token } = await api("/api/students/" + student.id + "/enrollment", {});
            el("enrollment-note").textContent = "Передайте ученику логин " + student.username +
              " и ссылку. Она действует три дня и открывается для регистрации один раз.";
            el("enrollment-url").value = location.origin + "/student/register#" + token;
            feedback("enrollment-feedback", "");
            el("enrollment-dialog").showModal();
          } catch (error) {
            feedback("roster-error", message(error));
          } finally {
            invitation.disabled = false;
          }
        });
        record.append(content, button("Карточка", () =>
          openProfile(student.id, (error) => feedback("roster-error", error), roster)), invitation);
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

  async function assign(id, report) {
    try {
      const { students, student } = await boardApi(id, "assignment");
      assignment = id;
      const option = (name, value) => {
        const item = node("option", name);
        item.value = value;
        return item;
      };
      el("assignment-student").replaceChildren(option("Без назначения", ""), ...students.map((record) =>
        option(record.name + " (" + record.username + ")", record.id)));
      el("assignment-student").value = student?.id || "";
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
    await boardApi(assignment, "assignment", { student: el("assignment-student").value || null });
    el("assignment-dialog").close();
  });

  function editHomework(task) {
    homework.task = task?.id || uid();
    homework.create = !task;
    el("homework-text").value = task?.text || "";
    el("homework-due").value = task ? localDate(task.due) : "";
    show("homework-form");
    el("homework-text").focus();
  }

  async function loadHomework() {
    const { homework: tasks, student } = await boardApi(homework.id, "homework", undefined, homework.readOnly);
    homework.student = student?.id;
    show("homework-new", Boolean(student));
    show("homework-assignee", !homework.readOnly);
    el("homework-assignee").textContent = student ? student.name : "Сначала назначьте ученика на доску.";
    rows("homework-list", tasks.map((task) => homeworkRow(task,
      student ? { edit: editHomework, change: changeHomework } : {})), "Заданий на этой доске пока нет.");
  }

  async function changeHomework(task, action) {
    if (action === "delete" && !window.confirm("Удалить домашнее задание?")) return;
    try {
      await boardApi(homework.id, "homework", { id: task.id, action, student: homework.student });
      await loadHomework();
    } catch (error) {
      feedback("homework-error", message(error));
    }
  }

  async function openHomework(id, readOnly, report) {
    homework = { id, readOnly };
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
  submit("homework-form", "homework-error", async () => {
    const due = Math.floor(new Date(el("homework-due").value).getTime() / 1000);
    await boardApi(homework.id, "homework", {
      id: homework.task, create: homework.create, student: homework.student, text: el("homework-text").value, due,
    });
    show("homework-form", false);
    await loadHomework();
  });

  async function openProfile(id, report, saved) {
    try {
      const current = await api("/api/students/" + id + "/profile");
      profile = { id, saved };
      for (const [field, value] of Object.entries(current)) el("profile-" + field).value = value;
      feedback("profile-error", "");
      el("profile-dialog").showModal();
    } catch (error) {
      report(message(error));
    }
  }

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
    control.onclick = () => el(control.dataset.close).close();
  }
  return { assign, editNotes, openHomework, openLessons, portal, register, requireStudent, roster };
}
