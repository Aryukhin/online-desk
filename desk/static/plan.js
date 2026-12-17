import { uid } from "./canvas.js";

const el = id => document.getElementById(id);
const statusText = { done: "Пройдено", current: "Изучаем", next: "Впереди" };

function element(tag, className, text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function drawing(viewBox, path, className) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("class", className);
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("preserveAspectRatio", "none");
  const line = document.createElementNS(ns, "path");
  line.setAttribute("d", path);
  svg.append(line);
  return svg;
}

function step(topic, index, last, animate, open, statusLabels, badge, summary) {
  const row = element("li", "plan-step " + topic.status);
  if (!last) {
    row.append(drawing("0 0 100 100", "M0 0 C0 48 100 52 100 100", "plan-trail"));
  }
  const button = element("button", "plan-topic");
  button.type = "button";
  button.dataset.topic = topic.id;
  button.setAttribute("aria-haspopup", "dialog");
  if (topic.status === "current") button.setAttribute("aria-current", "step");
  const disk = element("span", "plan-disk", index + 1);
  disk.setAttribute("aria-hidden", "true");
  if (topic.status === "done") {
    disk.replaceChildren(drawing("0 0 24 24", "M4 12.5 L9.5 18 L20 6", "plan-check"));
    if (animate) disk.classList.add("newly-done");
  }
  const copy = element("span", "plan-copy");
  const label = (statusLabels[topic.status] || statusText[topic.status]) + (badge ? " · " + badge : "");
  copy.append(element("span", "plan-label", label),
    element("strong", "plan-title", topic.title));
  const brief = summary || topic.description;
  if (brief) copy.append(element("span", "plan-summary", brief));
  button.append(disk, copy);
  button.onclick = () => open(index, topic);
  row.append(button);
  return row;
}

function linkified(container, text) {
  for (const part of text.split(/(https?:\/\/[^\s]+)/g)) {
    if (/^https?:\/\//.test(part)) {
      const link = element("a", "", part);
      link.href = part;
      link.target = "_blank";
      link.rel = "noopener";
      container.append(link);
    } else {
      container.append(part);
    }
  }
}

function lessonSection(heading, ...children) {
  const section = element("section", "lesson-section");
  section.append(element("h3", "", heading), ...children);
  return section;
}

function renderLesson(container, lesson, note) {
  container.replaceChildren();
  if (!lesson) {
    const plain = element("p", "lesson-plain");
    linkified(plain, note || "");
    container.append(plain);
    return;
  }
  const body = element("div", "lesson-body");
  if (lesson.why) {
    const why = element("div", "lesson-callout lesson-why");
    why.append(element("strong", "", "Зачем это в ML и CV"), element("p", "", lesson.why));
    body.append(why);
  }
  if (lesson.intuition) {
    body.append(lessonSection("Интуиция", element("p", "", lesson.intuition)));
  }
  if (lesson.formulas?.length) {
    const list = element("div", "lesson-formulas");
    for (const item of lesson.formulas) {
      const card = element("div", "lesson-formula");
      card.append(element("code", "lesson-expr", item.expr));
      if (item.note) card.append(element("small", "", item.note));
      list.append(card);
    }
    body.append(lessonSection("Ключевые формулы", list));
  }
  if (lesson.example) {
    const steps = element("ol", "lesson-steps");
    for (const line of lesson.example.steps || []) steps.append(element("li", "", line));
    const items = [element("p", "lesson-task", lesson.example.task), steps];
    if (lesson.example.answer) items.push(element("p", "lesson-answer", "Итог: " + lesson.example.answer));
    body.append(lessonSection("Разбор на примере", ...items));
  }
  if (lesson.pitfall) {
    const warn = element("div", "lesson-callout lesson-pitfall");
    warn.append(element("strong", "", "Частая ошибка"), element("p", "", lesson.pitfall));
    body.append(warn);
  }
  if (lesson.code) {
    const pre = element("pre", "lesson-code");
    pre.append(element("code", "", lesson.code));
    body.append(lessonSection("В PyTorch", pre));
  }
  if (lesson.practice?.length) {
    const checks = element("div", "lesson-checks");
    lesson.practice.forEach((item, idx) => {
      const card = element("div", "lesson-check");
      card.append(element("p", "lesson-q", (idx + 1) + ". " + item.q));
      const reveal = element("details", "lesson-reveal");
      reveal.append(element("summary", "", "Показать разбор и ответ"), element("p", "", item.answer));
      card.append(reveal);
      checks.append(card);
    });
    body.append(lessonSection("Проверь себя (сначала на бумаге)", checks));
  }
  const cleanNote = (note || "").trim();
  if (cleanNote && cleanNote !== lesson.summary && cleanNote !== lesson.summary + "." && !cleanNote.startsWith("Занятие 1 ·")) {
    const box = element("div", "lesson-callout lesson-note");
    box.append(element("strong", "", "Моя заметка"));
    const p = element("p", "");
    linkified(p, cleanNote);
    box.append(p);
    body.append(box);
  }
  if (lesson.notebook || lesson.links?.length) {
    const footer = element("div", "lesson-links");
    if (lesson.notebook) {
      const nb = element("a", "lesson-pill", lesson.notebook + " ↓");
      nb.href = "/api/teacher/math-ml.ipynb";
      nb.download = "math-ml.ipynb";
      footer.append(nb);
    }
    for (const item of lesson.links || []) {
      const link = element("a", "lesson-pill", item.label + " ↗");
      link.href = item.url;
      link.target = "_blank";
      link.rel = "noopener";
      footer.append(link);
    }
    body.append(lessonSection("Практика и источники", footer));
  }
  container.append(body);
}

export function renderRoute(panel, {
  topics,
  heading = "План обучения",
  statusLabels = statusText,
  emptyText = "",
  addLabel = "Добавить тему",
  jumpLabel = "К текущей теме",
  canAdd = false,
  finishedId = null,
  onOpen,
  onAdd,
  topicMeta,
  headerActions = [],
}) {
  const done = topics.filter(item => item.status === "done").length;
  const header = element("header", "plan-header");
  const intro = element("div", "plan-intro");
  intro.append(element("h2", "", heading));
  if (topics.length) {
    const progress = element("p", "plan-count", done === topics.length
      ? "Все темы пройдены" : "Пройдено " + done + " из " + topics.length);
    progress.setAttribute("role", "status");
    intro.append(progress);
  }
  header.append(intro);
  for (const control of headerActions) header.append(control);
  if (topics.length > 5 && topics.some(topic => topic.status === "current")) {
    const jump = element("button", "quiet plan-jump", jumpLabel);
    jump.type = "button";
    jump.onclick = () => {
      const current = panel.querySelector('[aria-current="step"]');
      current?.focus({ preventScroll: true });
      current?.scrollIntoView({ block: "center" });
    };
    header.append(jump);
  }
  const add = element("button", "primary plan-add", addLabel);
  add.type = "button";
  add.onclick = () => onAdd?.();
  if (canAdd && topics.length && topics.length < 100) header.append(add);
  panel.replaceChildren(header);
  if (!topics.length) {
    const empty = element("div", "plan-empty");
    const sketch = drawing("0 0 146 64", "M12 43 C46 43 34 16 73 16 S100 43 134 43", "plan-sketch");
    for (const [x, y] of [[14, 43], [73, 16], [132, 43]]) {
      const disk = document.createElementNS(sketch.namespaceURI, "circle");
      disk.setAttribute("cx", x);
      disk.setAttribute("cy", y);
      disk.setAttribute("r", 10);
      sketch.append(disk);
    }
    empty.append(sketch);
    empty.append(element("p", "", emptyText));
    if (canAdd) empty.append(add);
    panel.append(empty);
    return;
  }
  const meter = element("progress", "plan-meter");
  meter.max = topics.length;
  meter.value = done;
  meter.setAttribute("aria-label", "Пройдено тем");
  const list = element("ol", "plan-path");
  topics.forEach((topic, i) => {
    const meta = topicMeta ? topicMeta(topic, i) : {};
    list.append(step(topic, i, i === topics.length - 1, topic.id === finishedId,
      onOpen, statusLabels, meta?.badge, meta?.summary));
  });
  panel.append(meter, list);
}

export function renderPlan(panel, plan, save, finishedId) {
  const { topics, hints, lessons } = plan;
  const open = index => topicDialog(panel, plan, save, index);
  renderRoute(panel, {
    topics,
    heading: "План обучения",
    statusLabels: statusText,
    emptyText: hints ? "Добавь первую тему своего плана." : save
      ? "Начните с первой темы. Ученик увидит её в своём кабинете."
      : "Здесь появятся темы, которые добавит преподаватель.",
    canAdd: Boolean(save),
    finishedId,
    onOpen: open,
    onAdd: () => open(topics.length),
    topicMeta: topic => ({ badge: hints?.get(topic.id), summary: lessons?.[topic.id]?.summary }),
  });
}

function topicDialog(panel, plan, save, index) {
  const { topics, revision } = plan;
  const topic = topics[index];
  const dialog = el("topic-dialog");
  const form = el("topic-editor");
  const remove = el("topic-remove");
  const close = el("topic-close");
  const submit = el("topic-save");
  const title = el("topic-title");
  const description = el("topic-description");
  const position = el("topic-position");
  const status = el("topic-status");
  const error = el("topic-error");
  const personal = Boolean(plan.hints);
  const edit = el("topic-edit");
  const details = el("topic-detail");
  let preview = personal && Boolean(topic);
  let deleting = false;
  let busy = false;
  const heading = save ? (topic ? "Изменить тему" : "Новая тема") : topic.title;
  el("topic-heading").textContent = heading;
  el("topic-fields").hidden = !save;
  el("topic-detail").hidden = Boolean(save);
  el("topic-detail").textContent = topic?.description || statusText[topic?.status] || "";
  remove.hidden = !save || !topic;
  submit.hidden = !save;
  submit.className = "primary";
  submit.textContent = "Сохранить";
  close.textContent = save ? "Отмена" : "Закрыть";
  error.hidden = true;
  title.value = topic?.title || "";
  description.value = topic?.description || "";
  const otherCurrent = topics.find(item => item !== topic && item.status === "current");
  const anotherNext = topics.some(item => item !== topic && item.status === "next");
  status.value = topic?.status || (otherCurrent ? "next" : "current");
  status.options[0].disabled = !otherCurrent && !anotherNext;
  position.replaceChildren();
  for (let i = 0; i < topics.length + (topic ? 0 : 1); i++) {
    position.add(new Option(String(i + 1)));
  }
  position.selectedIndex = index;
  const hint = el("topic-hint");
  status.onchange = () => {
    hint.textContent = status.value === "current" && otherCurrent
      ? "Предыдущая текущая тема вернётся в раздел «Впереди»."
      : status.value !== "current" && !otherCurrent && anotherNext
        ? "Текущей станет первая непройденная тема."
        : personal ? "Эта тема видна только преподавателю." : "Название и описание увидит ученик.";
  };
  status.onchange();
  dialog.classList.toggle("personal-topic", personal);
  edit.hidden = !preview;
  if (preview) {
    el("topic-heading").textContent = topic.title;
    el("topic-fields").hidden = true;
    details.hidden = false;
    renderLesson(details, plan.lessons?.[topic.id], topic.description);
    remove.hidden = true;
    close.textContent = "Закрыть";
    submit.hidden = topic.status === "done";
    submit.textContent = topic.status === "current" ? "Отметить пройденной" : "Сделать текущей";
    edit.onclick = () => {
      preview = false;
      edit.hidden = true;
      details.hidden = true;
      remove.hidden = false;
      submit.hidden = false;
      submit.textContent = "Сохранить";
      close.textContent = "Отмена";
      el("topic-heading").textContent = heading;
      el("topic-fields").hidden = false;
      title.focus();
    };
  }
  close.onclick = () => dialog.close();
  dialog.oncancel = event => { if (busy) event.preventDefault(); };
  remove.onclick = () => {
    deleting = true;
    el("topic-heading").textContent = "Удалить тему?";
    el("topic-fields").hidden = true;
    el("topic-detail").textContent = topic.title;
    el("topic-detail").hidden = false;
    remove.hidden = true;
    submit.textContent = "Удалить тему";
    submit.className = "danger";
    error.hidden = true;
    close.focus();
  };
  form.noValidate = true;
  form.onsubmit = async event => {
    event.preventDefault();
    if (!save || busy) return;
    if (!deleting && !title.value.trim()) {
      error.textContent = "Введите название темы.";
      error.hidden = false;
      title.focus();
      return;
    }
    const next = topics.filter(item => item !== topic).map(item => ({ ...item }));
    const id = topic?.id || uid();
    if (preview) status.value = topic.status === "current" ? "done" : "current";
    if (!deleting) {
      if (status.value === "current") {
        for (const item of next) if (item.status === "current") item.status = "next";
      } else if (status.value === "next" && !otherCurrent) {
        next.find(item => item.status === "next").status = "current";
      }
      next.splice(position.selectedIndex, 0, {
        id, title: title.value.trim(), description: description.value.trim(), status: status.value,
      });
    }
    busy = true;
    error.hidden = true;
    for (const field of form.elements) field.disabled = true;
    try {
      const saved = await save({ revision, topics: next });
      dialog.close();
      renderPlan(panel, saved, save, topic?.status !== "done" ? id : null);
      const target = deleting ? saved.topics[Math.min(index, saved.topics.length - 1)]?.id : id;
      panel.querySelector(target ? '[data-topic="' + target + '"]' : ".plan-add")?.focus();
    } catch (e) {
      error.textContent = e.status ? e.message : "Нет связи с сервером. Повторите сохранение.";
      error.hidden = false;
    } finally {
      busy = false;
      for (const field of form.elements) field.disabled = false;
    }
  };
  dialog.showModal();
  dialog.scrollTop = 0;
  if (save && !preview) title.focus();
}
