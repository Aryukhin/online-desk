import { renderPlan } from "./plan.js";

const el = id => document.getElementById(id);
const titles = { A: "Входная диагностика", B: "Итоговая проверка" };
const dateFormat = new Intl.DateTimeFormat("ru", { dateStyle: "medium", timeStyle: "short" });

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function action(text, click, className = "") {
  const button = node("button", text, className);
  button.type = "button";
  button.onclick = click;
  return button;
}

function score(rows) {
  const points = group => group.filter(row => row.passed).length;
  return "ML " + points(rows.slice(0, 10)) + "/10 · Школа " + points(rows.slice(10)) + "/2";
}

function recommendations(data, course) {
  const variant = course.latest;
  const hints = new Map();
  if (!variant) return hints;
  const rows = course.results[variant].rows;
  const weak = new Set();
  data.tests[variant].forEach((task, i) => {
    for (const week of task.weeks) {
      if (!rows[i].passed) weak.add(week);
      hints.set(data.topicIds[week - 1], weak.has(week) ? "Повторить" : "Проверить на новом примере");
    }
  });
  return hints;
}

function field(label, options) {
  const wrap = node("label", label);
  const control = node(options ? "select" : "input");
  if (options) {
    control.add(new Option("Выбери ответ", ""));
    for (const option of options) control.add(new Option(option));
  } else {
    control.type = "text";
    control.maxLength = 40;
    control.autocomplete = "off";
  }
  wrap.append(control);
  return { wrap, control };
}

export function showCourse(data, api) {
  let course = data.course;
  const dialog = el("quiz-dialog");
  const form = el("quiz-form");
  const drafts = {};
  const panel = el("teacher-plan");

  function plan() {
    return { ...course, hints: recommendations(data, course), lessons: data.lessons || {} };
  }

  async function save(payload) {
    course = await api("/api/teacher/course", payload);
    renderSummary();
    return plan();
  }

  function offerReviewOrder(advice, weak) {
    const ids = new Set(weak.map(topic => topic.id));
    const eligible = topic => topic.status !== "done" && data.topicIds.includes(topic.id);
    const pending = course.topics.filter(eligible);
    const ordered = [...pending.filter(topic => ids.has(topic.id)), ...pending.filter(topic => !ids.has(topic.id))];
    if (ordered.every((topic, i) => topic === pending[i])) return;
    const error = node("p", "", "error");
    error.setAttribute("role", "alert");
    const apply = action("Поставить повторение в начало", async () => {
      apply.disabled = true;
      const moveCurrent = pending.some(topic => topic.status === "current");
      let position = 0;
      const topics = course.topics.map(topic => {
        if (!eligible(topic)) return topic;
        const status = moveCurrent && position === 0 ? "current" : "next";
        return { ...ordered[position++], status };
      });
      try {
        const saved = await save({ revision: course.revision, topics });
        renderPlan(panel, saved, save);
        panel.scrollIntoView({ block: "start" });
      } catch (e) {
        apply.disabled = false;
        error.textContent = e.status ? e.message : "Не удалось сохранить порядок тем.";
      }
    }, "primary");
    advice.append(node("p", "Можно перенести слабые темы вперёд среди оставшихся занятий. Пройденные темы сохранят свои места."), apply, error);
  }

  function renderSummary() {
    const tests = el("course-tests");
    tests.replaceChildren();
    for (const variant of Object.keys(titles)) {
      const result = course.results[variant];
      const card = node("section", "", "school-panel");
      card.append(node("h2", titles[variant]));
      const actions = node("div", "", "course-actions");
      if (result) {
        card.append(node("strong", score(result.rows)), node("p", dateFormat.format(result.time * 1000)));
        actions.append(action("Разбор", () => openTest(variant, true)));
      } else {
        card.append(node("p", variant === "A"
          ? "12 задач · 45 минут. Решай на бумаге, затем введи ответы."
          : "После темы 11. Проверь математику, затем переходи к коду и статье."));
      }
      const label = drafts[variant] ? "Продолжить" : result ? "Пройти заново" : "Начать";
      actions.append(action(label, () => openTest(variant), variant === "A" && !result ? "primary" : ""));
      card.append(actions);
      tests.append(card);
    }
    const advice = el("course-advice");
    advice.replaceChildren();
    if (!course.latest) {
      advice.append(node("h2", "Два занятия по часу в неделю"),
        node("p", "Начни с входной диагностики. По ответам в плане появятся отметки для повторения. Открой тему, чтобы посмотреть задания, изменить порядок или отметить прогресс."));
      return;
    }
    const hints = recommendations(data, course);
    const rows = course.results[course.latest].rows;
    const ready = rows.slice(0, 10).filter(row => row.passed).length >= 8 &&
      [4, 6, 9, 10].every(number => rows[number - 1].passed);
    const weak = course.topics.filter(topic => hints.get(topic.id) === "Повторить");
    advice.append(node("h2", ready ? "Можно перейти к практической проверке" : "Что повторить"),
      node("p", ready ? "Выполни задания по коду и статье из блока 12. Через неделю проверь освоенные темы на новых примерах."
        : "Повтори отмеченные темы. Для зачёта нужны 8/10 по ML и верные ответы на задания 4, 6, 9 и 10."));
    if (weak.length) {
      const links = node("div", "", "course-actions");
      for (const topic of weak) {
        links.append(action(topic.title, () => panel.querySelector('[data-topic="' + topic.id + '"]')?.click(), "small"));
      }
      advice.append(links);
      offerReviewOrder(advice, weak);
    }
    const school = data.tests[course.latest].slice(10).filter((_, i) => !rows[i + 10].passed);
    if (school.length) advice.append(node("p", "Для уроков повтори эти темы отдельно — " +
      school.map(item => item.name.toLowerCase()).join(", ") + "."));
  }

  function openTest(variant, review = false) {
    const tasks = data.tests[variant];
    const result = course.results[variant];
    const answers = [];
    const close = el("quiz-close");
    el("quiz-title").textContent = titles[variant];
    form.replaceChildren(node("p", review ? score(result.rows) :
      "35 минут на задания 1–10 и 10 минут на 11–12. Вводи числа или дроби, например −0,8 или −4/5. Округляй до четырёх знаков. Пропуски и догадки дают 0 баллов."));
    if (!review) {
      form.append(node("p", "Черновик доступен до обновления страницы. После проверки сохранится последняя попытка этого варианта."));
    }
    tasks.forEach((task, i) => {
      if (i === 10) form.append(node("h2", "Школьная практика"));
      const row = review ? result.rows[i] : drafts[variant]?.[i];
      const box = node("fieldset", "", "quiz-item");
      box.append(node("legend", (i + 1) + ". " + task.name), node("p", task.text));
      if (review) {
        box.classList.add(row.passed ? "passed" : "retry");
        box.append(node("strong", row.passed ? "Верно" : row.unsure ? "Догадка · повторить" : "Повторить"),
          node("p", "Твой ответ — " + row.values.map(value => value || "пропуск").join(" · ")),
          node("p", "Решение — " + row.key.join(" · ") + ". " + row.explanation));
      } else {
        const group = node("div", "", "quiz-fields");
        const controls = task.labels.map((label, j) => {
          const { wrap, control } = field(label, data.options[label]);
          control.value = row?.values[j] || "";
          group.append(wrap);
          return control;
        });
        const unsure = node("input");
        unsure.type = "checkbox";
        unsure.checked = row?.unsure || false;
        const doubt = node("label", "", "quiz-doubt");
        doubt.append(unsure, "Есть сомнения или потребовалась подсказка");
        box.append(group, doubt);
        answers.push(() => ({ values: controls.map(input => input.value.trim()), unsure: unsure.checked }));
      }
      form.append(box);
    });
    const error = node("p", "", "error");
    error.setAttribute("role", "alert");
    const submit = node("button", "Проверить и сохранить", "primary");
    if (!review) form.append(error, submit);
    else form.append(action("Вернуться к плану", () => dialog.close()));
    close.onclick = () => dialog.close();
    dialog.oncancel = event => { if (submit.disabled) event.preventDefault(); };
    dialog.onclose = () => {
      if (!review) {
        drafts[variant] = answers.map(read => read());
        renderSummary();
      }
    };
    form.onkeydown = event => {
      if (event.key === "Enter" && event.target.tagName === "INPUT") event.preventDefault();
    };
    form.onsubmit = async event => {
      event.preventDefault();
      if (review || submit.disabled) return;
      const values = answers.map(read => read());
      if (!values.some(item => item.values.some(Boolean))) {
        error.textContent = "Введи хотя бы один ответ.";
        return;
      }
      close.disabled = true;
      for (const control of form.elements) control.disabled = true;
      try {
        const saved = await save({ revision: course.revision, variant, answers: values });
        delete drafts[variant];
        renderPlan(panel, saved, save);
        openTest(variant, true);
      } catch (e) {
        error.textContent = e.status ? e.message : "Не удалось сохранить результат. Проверь соединение.";
      } finally {
        close.disabled = false;
        for (const control of form.elements) control.disabled = false;
      }
    };
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
    close.focus();
  }

  renderSummary();
  renderPlan(panel, plan(), save);
}
