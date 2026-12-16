"""Private course for this installation's single teacher account."""

import json
import math
import re
import time
from fractions import Fraction
from pathlib import Path

from .plan import validate_plan
from .protocol import ApiError, require, text_field

MATERIALS = Path(__file__).with_name("learning")
DEFAULT_TOPICS = json.loads((MATERIALS / "sol-main.json").read_text())
LESSONS = json.loads((MATERIALS / "lessons.json").read_text())
TOPIC_IDS = [item["id"] for item in DEFAULT_TOPICS]

# The two variants use the same skills and question order as the printable worksheets.
SKILLS = [
    ("Логарифм", [1, 2], ["Корень x", "Нижняя граница ОДЗ (x > …)"]),
    ("График", [1, 2], ["x вершины", "y вершины", "Слева от вершины"]),
    ("Векторы", [3], ["Скалярное произведение", "Косинус"]),
    ("Матрицы", [4], ["Строк", "Столбцов", "Слагаемых в элементе"]),
    ("Производная", [5], ["Наклон", "x минимума"]),
    ("Цепное правило", [6], ["Производная в точке"]),
    ("Условная вероятность", [9], ["Precision", "Recall"]),
    ("Ожидание и дисперсия", [9], ["E[X]", "Var(X)"]),
    ("Градиент", [7, 8], ["∂L/∂u", "∂L/∂v"]),
    ("Softmax", [10], ["p₁", "p₂", "Потеря", "После сдвига"]),
    ("Геометрия", [], ["Высота"]),
    ("Первообразная", [], ["Свободный член C"]),
]
OPTIONS = {
    "Слева от вершины": ["Возрастает", "Убывает"],
    "Потеря": ["0", "ln 2", "ln 3", "ln 4"],
    "После сдвига": ["Потеря растёт", "Потеря падает", "Потеря та же"],
}
TESTS = {
    "A": [
        ("Реши log₂(x − 3) = 2. Укажи область определения.", [7, 3], "x − 3 = 4. Аргумент положителен при x > 3."),
        ("Найди вершину параболы y = (x − 2)² − 1 и определи направление слева от неё.",
         [2, -1, "Убывает"], "Квадрат минимален при x = 2. Слева функция убывает, справа возрастает."),
        ("Даны векторы (3, 4) и (1, 0). Найди произведение и косинус угла.",
         [3, "3/5"], "Раздели скалярное произведение 3 на произведение норм 5 и 1."),
        ("X имеет размер 8×64, W — 64×10. Определи форму XW и длину суммы для одного элемента.",
         [8, 10, 64], "По общей размерности 64 идёт суммирование."),
        ("Для f(x) = x² − 4x найди f′(1) и точку минимума на [0, 3].", [-2, 2], "f′(x) = 2x − 4. При x = 2 знак меняется с минуса на плюс."),
        ("Выведи производную ln(1 + x²) и вычисли её при x = 1.", [1], "По цепному правилу получаем 2x/(1 + x²)."),
        ("Из 1000 кадров 20 с дефектом. Модель нашла 16 из них и дала ещё 24 ложные тревоги. Введи доли.",
         ["2/5", "4/5"], "Precision = 16/40, recall = 16/20."),
        ("X равен 0 или 2 с равными вероятностями. Найди среднее и дисперсию.", [1, 1], "E[X²] − E[X]² = 2 − 1."),
        ("Найди градиент L = (2u + v − 1)² в точке (1, 1).", [8, 4], "2 · (2u + v − 1) · (2, 1) = 4 · (2, 1)."),
        ("Для z = (0, 0) вычисли softmax и −ln p₁. Что изменится при добавлении 7 к обоим логитам?",
         ["1/2", "1/2", "ln 2", "Потеря та же"], "Общий множитель exp(7) сокращается. Оба класса равновероятны."),
        ("Катеты прямоугольного треугольника 6 и 8. Найди высоту к гипотенузе через площадь.",
         ["24/5"], "Гипотенуза равна 10. Из 10h = 6 · 8 следует h = 4,8."),
        ("Восстанови F, если F′(x) = 3x² − 2 и F(0) = 4. Укажи C.", [4], "F(x) = x³ − 2x + 4."),
    ],
    "B": [
        ("Реши уравнение log по основанию 1/3 от (2x − 1) равен −1. Укажи область определения.",
         [2, "1/2"], "2x − 1 = 3. Аргумент положителен при x > 1/2."),
        ("Найди вершину y = 3 − (x + 1)² и определи направление слева от неё.",
         [-1, 3, "Возрастает"], "Вершина соответствует максимуму. Справа функция убывает."),
        ("Даны векторы (−4, 3) и (2, 0). Найди произведение и косинус угла.",
         [-8, "-4/5"], "Нормы равны 5 и 2. Косинус равен −8/10."),
        ("Q имеет размер 5×32, K — 7×32. Определи форму QKᵀ и длину суммы для одного элемента.",
         [5, 7, 32], "Строки Q сравниваются со строками K по 32 координатам."),
        ("Для f(x) = 2x² + 4x найди f′(0) и точку минимума на [−3, 2].",
         [4, -1], "f′(x) = 4x + 4. Производная меняет знак при x = −1."),
        ("Выведи производную ln(1 + 3x²) и вычисли её при x = 1.", ["3/2"], "По цепному правилу получаем 6x/(1 + 3x²)."),
        ("Из 500 снимков 50 с дефектом. Модель пропустила 10 дефектов и всего подала 80 тревог. Введи доли.",
         ["1/2", "4/5"], "Истинных срабатываний 40. Precision = 40/80, recall = 40/50."),
        ("X равен 0 с вероятностью 3/4 и 4 с вероятностью 1/4. Найди среднее и дисперсию.",
         [1, 3], "E[X²] − E[X]² = 4 − 1."),
        ("Найди градиент L = 0,5 · (u − 3v + 2)² в точке (2, 0).", [4, -12], "При подстановке получаем 4 · (1, −3)."),
        ("Для z = (ln 2, 0) вычисли softmax и −ln p₂. Что изменится при вычитании 5 из обоих логитов?",
         ["2/3", "1/3", "ln 3", "Потеря та же"], "Экспоненты относятся как 2 к 1. Общий множитель exp(−5) сокращается."),
        ("Катеты прямоугольного треугольника 5 и 12. Найди высоту к гипотенузе через площадь.",
         ["60/13"], "Гипотенуза равна 13. Из 13h = 5 · 12 получаем h = 60/13."),
        ("Восстанови F, если F′(x) = 2x + 3 и F(1) = 0. Укажи C.", [-4], "F(x) = x² + 3x − 4."),
    ],
}


def read_course(db):
    row = db.execute("SELECT value FROM settings WHERE key='teacher-course'").fetchone()
    if row:
        return json.loads(row["value"])
    return {"revision": 0, "topics": DEFAULT_TOPICS, "results": {}}


def profile(db):
    questions = {}
    for variant, items in TESTS.items():
        questions[variant] = [
            {"name": name, "weeks": weeks, "labels": labels, "text": question[0]}
            for (name, weeks, labels), question in zip(SKILLS, items)
        ]
    return {"course": read_course(db), "tests": questions, "options": OPTIONS, "topicIds": TOPIC_IDS, "lessons": LESSONS}


def matches(value, expected, label):
    if label in OPTIONS:
        return value == expected
    number = value.strip().replace(",", ".").replace("−", "-")
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:[.][0-9]*|/[0-9]+)?|[.][0-9]+)", number):
        return False
    try:
        actual = Fraction(number)
        return math.isclose(float(actual), float(Fraction(expected)), abs_tol=0.00005)
    except (ValueError, ZeroDivisionError, OverflowError):
        return False


def grade(variant, answers):
    require(isinstance(answers, list) and len(answers) == len(SKILLS))
    rows = []
    for (_, _, labels), (_, expected, explanation), item in zip(SKILLS, TESTS[variant], answers):
        require(isinstance(item, dict) and type(item.get("unsure")) is bool)
        values = item.get("values")
        require(isinstance(values, list) and len(values) == len(labels))
        require(all(text_field(v, 40, allow_empty=True) for v in values))
        correct = all(matches(v, e, label) for v, e, label in zip(values, expected, labels))
        rows.append({"values": values, "unsure": item["unsure"], "passed": correct and not item["unsure"],
                     "key": expected, "explanation": explanation})
    return {"rows": rows, "time": int(time.time())}


def update_course(db, data):
    revision = data.get("revision")
    require(type(revision) is int and revision >= 0)
    variant = data.get("variant")
    if "topics" in data:
        require(set(data) == {"revision", "topics"})
        _, topics = validate_plan(data)
    else:
        require(variant in ("A", "B"))
        result = grade(variant, data.get("answers"))
    db.execute("BEGIN IMMEDIATE")
    course = read_course(db)
    if course["revision"] != revision:
        raise ApiError(409, "Профиль изменился в другой вкладке. Обнови страницу.")
    if "topics" in data:
        course["topics"] = topics
    else:
        course["results"][variant] = result
        course["latest"] = variant
    course["revision"] += 1
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('teacher-course',?)",
               (json.dumps(course, ensure_ascii=False),))
    return course
