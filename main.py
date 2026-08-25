import logging
import os
import re
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib import font_manager
import psycopg2
import telebot
from dotenv import load_dotenv
from telebot import types
from telebot import apihelper

apihelper.RETRY_ON_ERROR = True
apihelper.CONNECT_TIMEOUT = 30


load_dotenv(Path(__file__).resolve().parent.parent / ".env")
load_dotenv(Path(__file__).resolve().parent / ".env")

TOKEN = os.getenv("TG_BOT_TOKEN")
if not TOKEN:
    raise SystemExit("TG_BOT_TOKEN is not found")

try:
    conn = psycopg2.connect(
        host=os.getenv("DB_HOST"),
        port=os.getenv("DB_PORT"),
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
    )
    conn.autocommit = True
    cursor = conn.cursor()
    print("Подключение к базе данных успешно")
except psycopg2.Error as e:
    raise SystemExit(f"Ошибка при подключении к базе данных: {e}")

cursor.execute(
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id SERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        kind VARCHAR(10) NOT NULL CHECK (kind IN ('income', 'expense')),
        amount NUMERIC(12, 2) NOT NULL,
        category VARCHAR(64) NOT NULL DEFAULT 'другое',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """
)
cursor.execute(
    "CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions (user_id)"
)

bot = telebot.TeleBot(TOKEN)
pending = {}

MONTHS = (
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
)
MONTHS_SHORT = (
    "янв", "фев", "мар", "апр", "май", "июн",
    "июл", "авг", "сен", "окт", "ноя", "дек",
)


def setup_charts_font():
    for path in (
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial Unicode.ttf",
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        if Path(path).exists():
            font_manager.fontManager.addfont(path)
            plt.rcParams["font.family"] = font_manager.FontProperties(fname=path).get_name()
            return
    plt.rcParams["font.family"] = "DejaVu Sans"


setup_charts_font()
plt.rcParams["axes.unicode_minus"] = False


def main_keyboard():
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True)
    kb.row("➕ Доход", "➖ Расход")
    kb.row("💰 Баланс", "📋 История")
    kb.row("📅 Этот месяц", "📊 Графики")
    return kb


def parse_amount(text: str) -> Decimal | None:
    try:
        value = Decimal(text.replace(",", ".").replace(" ", ""))
    except InvalidOperation:
        return None
    if value <= 0:
        return None
    return value.quantize(Decimal("0.01"))


def parse_record(text: str):
    parts = text.split(maxsplit=1)
    if not parts:
        return None, None
    amount = parse_amount(parts[0])
    category = parts[1].strip()[:64] if len(parts) > 1 else "другое"
    return amount, category or "другое"


CATEGORY_STOPWORDS = {
    "купил", "купила", "купили", "купить", "куплю",
    "взял", "взяла", "оплатил", "оплатила", "заплатил", "заплатила",
    "потратил", "потратила", "получил", "получила",
    "это", "этот", "эта", "для", "про",
    "на", "в", "во", "и", "с", "со", "за", "по", "от", "из", "к", "ко", "у", "о", "об",
}


def normalize_category(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text.strip().lower())
    return cleaned[:64] or "другое"


def category_tokens(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[а-яёa-z0-9]+", text.lower())
        if word not in CATEGORY_STOPWORDS and len(word) >= 3
    }


def categories_similar(left: str, right: str) -> bool:
    if left == right:
        return True
    if min(len(left), len(right)) >= 3 and (left in right or right in left):
        return True
    return bool(category_tokens(left) & category_tokens(right))


def pick_canonical_category(names: list[str]) -> str:
    token_sets = [category_tokens(name) for name in names]
    token_sets = [tokens for tokens in token_sets if tokens]
    shared = set.intersection(*token_sets) if token_sets else set()
    if shared:
        as_full_name = [name for name in names if name in shared]
        if as_full_name:
            return min(as_full_name, key=lambda name: (len(name), name))
        return min(shared, key=lambda name: (len(name), name))
    return min(names, key=lambda name: (len(name), name))


def canonical_category_map(names: set[str]) -> dict[str, str]:
    names = list(names)
    parent = {name: name for name in names}

    def find(name: str) -> str:
        while parent[name] != name:
            parent[name] = parent[parent[name]]
            name = parent[name]
        return name

    for i, left in enumerate(names):
        for right in names[i + 1 :]:
            if categories_similar(left, right):
                parent[find(right)] = find(left)

    clusters: dict[str, list[str]] = {}
    for name in names:
        clusters.setdefault(find(name), []).append(name)

    mapping = {}
    for group in clusters.values():
        canonical = pick_canonical_category(group)
        for name in group:
            mapping[name] = canonical
    return mapping


def unify_user_categories(user_id: int, extra: str | None = None) -> str | None:
    extra = normalize_category(extra) if extra is not None else None
    cursor.execute(
        "SELECT DISTINCT category FROM transactions WHERE user_id = %s",
        (user_id,),
    )
    existing = {row[0] for row in cursor.fetchall()}
    names = existing | ({extra} if extra is not None else set())
    if not names:
        return extra
    mapping = canonical_category_map(names)
    for old, new in mapping.items():
        if old != new and old in existing:
            cursor.execute(
                """
                UPDATE transactions
                SET category = %s
                WHERE user_id = %s AND category = %s
                """,
                (new, user_id, old),
            )
    return mapping.get(extra) if extra is not None else None


def add_transaction(user_id: int, kind: str, amount: Decimal, category: str):
    category = unify_user_categories(user_id, category)
    cursor.execute(
        """
        INSERT INTO transactions (user_id, kind, amount, category)
        VALUES (%s, %s, %s, %s)
        """,
        (user_id, kind, amount, category),
    )
    return category


def get_balance(user_id: int) -> Decimal:
    cursor.execute(
        """
        SELECT COALESCE(SUM(CASE WHEN kind = 'income' THEN amount ELSE -amount END), 0)
        FROM transactions
        WHERE user_id = %s
        """,
        (user_id,),
    )
    return cursor.fetchone()[0]


def get_history(user_id: int, limit: int = 10):
    cursor.execute(
        """
        SELECT kind, amount, category, created_at
        FROM transactions
        WHERE user_id = %s
        ORDER BY created_at DESC
        LIMIT %s
        """,
        (user_id, limit),
    )
    return cursor.fetchall()


def get_month_stats(user_id: int):
    cursor.execute(
        """
        SELECT
            COALESCE(SUM(CASE WHEN kind = 'income' THEN amount END), 0),
            COALESCE(SUM(CASE WHEN kind = 'expense' THEN amount END), 0)
        FROM transactions
        WHERE user_id = %s
          AND date_trunc('month', created_at) = date_trunc('month', NOW())
        """,
        (user_id,),
    )
    income, expense = cursor.fetchone()
    return income, expense, income - expense


def get_month_by_category(user_id: int, kind: str):
    cursor.execute(
        """
        SELECT category, SUM(amount)
        FROM transactions
        WHERE user_id = %s
          AND kind = %s
          AND date_trunc('month', created_at) = date_trunc('month', NOW())
        GROUP BY category
        ORDER BY SUM(amount) DESC
        """,
        (user_id, kind),
    )
    return cursor.fetchall()


def get_last_months_totals(user_id: int, months: int = 6):
    cursor.execute(
        """
        SELECT
            date_trunc('month', created_at) AS month,
            COALESCE(SUM(CASE WHEN kind = 'income' THEN amount END), 0),
            COALESCE(SUM(CASE WHEN kind = 'expense' THEN amount END), 0)
        FROM transactions
        WHERE user_id = %s
          AND created_at >= date_trunc('month', NOW()) - (%s - 1) * INTERVAL '1 month'
        GROUP BY 1
        ORDER BY 1
        """,
        (user_id, months),
    )
    return cursor.fetchall()


def fig_to_png(fig) -> BytesIO:
    buf = BytesIO()
    fig.savefig(buf, format="png", dpi=140, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


def build_category_pie(rows, title: str, cmap_name: str = "Set2"):
    if not rows:
        return None
    if len(rows) > 6:
        top = rows[:5]
        other = sum(float(amount) for _, amount in rows[5:])
        labels = [name for name, _ in top] + ["остальное"]
        values = [float(amount) for _, amount in top] + [other]
    else:
        labels = [name for name, _ in rows]
        values = [float(amount) for _, amount in rows]

    cmap = plt.get_cmap(cmap_name)
    colors = [cmap(i / max(len(values), 1)) for i in range(len(values))]

    fig, ax = plt.subplots(figsize=(7, 5))
    fig.patch.set_facecolor("#111827")
    ax.set_facecolor("#111827")
    wedges, texts, autotexts = ax.pie(
        values,
        labels=labels,
        autopct="%1.0f%%",
        startangle=90,
        pctdistance=0.72,
        colors=colors,
        textprops={"color": "white", "fontsize": 10},
    )
    for t in autotexts:
        t.set_color("#111827")
        t.set_fontweight("bold")
    now = datetime.now()
    ax.set_title(
        f"{title} — {MONTHS[now.month - 1]} {now.year}",
        color="white",
        pad=16,
    )
    return fig_to_png(fig)


def build_months_bar(rows):
    if not rows:
        return None
    labels = [MONTHS_SHORT[row[0].month - 1] for row in rows]
    income = [float(row[1]) for row in rows]
    expense = [float(row[2]) for row in rows]
    x = range(len(labels))
    width = 0.36

    fig, ax = plt.subplots(figsize=(8, 4.5))
    fig.patch.set_facecolor("#111827")
    ax.set_facecolor("#1f2937")
    ax.bar([i - width / 2 for i in x], income, width, label="Доходы", color="#34d399")
    ax.bar([i + width / 2 for i in x], expense, width, label="Расходы", color="#f87171")
    ax.set_xticks(list(x), labels)
    ax.set_title("Доходы и расходы по месяцам", color="white", pad=12)
    ax.tick_params(colors="white")
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#6b7280")
    ax.spines["bottom"].set_color("#6b7280")
    ax.yaxis.grid(True, color="#374151", linestyle="--", linewidth=0.6)
    ax.set_axisbelow(True)
    legend = ax.legend(facecolor="#1f2937", edgecolor="#1f2937", labelcolor="white")
    legend.get_frame().set_alpha(0.9)
    return fig_to_png(fig)


def format_money(amount) -> str:
    return f"{Decimal(amount):,.2f}".replace(",", " ").replace(".", ",")


def format_history(rows) -> str:
    if not rows:
        return "Пока нет операций."
    lines = []
    for kind, amount, category, created_at in rows:
        sign = "+" if kind == "income" else "-"
        when = created_at.strftime("%d.%m %H:%M")
        lines.append(f"{sign}{format_money(amount)} ₽ — {category} ({when})")
    return "\n".join(lines)


@bot.message_handler(commands=["start", "help"])
def start(message: types.Message):
    pending.pop(message.from_user.id, None)
    bot.send_message(
        message.chat.id,
        "Привет! Я бот для учёта финансов.\n\n"
        "Нажми кнопку или напиши так:\n"
        "• `+15000 зарплата`\n"
        "• `-250 еда`\n\n"
        "Команды: /баланс, /история, /месяц, /графики",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


@bot.message_handler(commands=["баланс", "balance"])
def cmd_balance(message: types.Message):
    send_balance(message)


@bot.message_handler(commands=["история", "history"])
def cmd_history(message: types.Message):
    send_history(message)


@bot.message_handler(commands=["месяц", "month"])
def cmd_month(message: types.Message):
    send_month(message)


@bot.message_handler(commands=["графики", "charts"])
def cmd_charts(message: types.Message):
    send_charts(message)


@bot.message_handler(func=lambda m: m.text == "💰 Баланс")
def btn_balance(message: types.Message):
    send_balance(message)


@bot.message_handler(func=lambda m: m.text == "📋 История")
def btn_history(message: types.Message):
    send_history(message)


@bot.message_handler(func=lambda m: m.text == "📅 Этот месяц")
def btn_month(message: types.Message):
    send_month(message)


@bot.message_handler(func=lambda m: m.text == "📊 Графики")
def btn_charts(message: types.Message):
    send_charts(message)


@bot.message_handler(func=lambda m: m.text in ("➕ Доход", "➖ Расход"))
def btn_kind(message: types.Message):
    kind = "income" if "Доход" in message.text else "expense"
    pending[message.from_user.id] = kind
    word = "доход" if kind == "income" else "расход"
    bot.send_message(
        message.chat.id,
        f"Введи сумму и категорию, например:\n`1200 {word}`",
        parse_mode="Markdown",
    )


def send_balance(message: types.Message):
    pending.pop(message.from_user.id, None)
    balance = get_balance(message.from_user.id)
    bot.send_message(
        message.chat.id,
        f"💰 Баланс: {format_money(balance)} ₽",
        reply_markup=main_keyboard(),
    )


def send_history(message: types.Message):
    pending.pop(message.from_user.id, None)
    unify_user_categories(message.from_user.id)
    rows = get_history(message.from_user.id)
    bot.send_message(
        message.chat.id,
        "📋 Последние операции:\n\n" + format_history(rows),
        reply_markup=main_keyboard(),
    )


def send_charts(message: types.Message):
    pending.pop(message.from_user.id, None)
    user_id = message.from_user.id
    unify_user_categories(user_id)
    income_pie = build_category_pie(
        get_month_by_category(user_id, "income"),
        "Доходы по категориям",
        "Set3",
    )
    expense_pie = build_category_pie(
        get_month_by_category(user_id, "expense"),
        "Расходы по категориям",
        "Set2",
    )
    bars = build_months_bar(get_last_months_totals(user_id))
    sent = False
    if income_pie:
        bot.send_photo(message.chat.id, income_pie, caption="Доходы по категориям за этот месяц")
        sent = True
    if expense_pie:
        bot.send_photo(message.chat.id, expense_pie, caption="Расходы по категориям за этот месяц")
        sent = True
    if bars:
        bot.send_photo(message.chat.id, bars, caption="Динамика за последние месяцы")
        sent = True
    if not sent:
        bot.send_message(
            message.chat.id,
            "Пока мало данных для графиков. Добавь доходы и расходы.",
            reply_markup=main_keyboard(),
        )


def send_month(message: types.Message):
    pending.pop(message.from_user.id, None)
    income, expense, total = get_month_stats(message.from_user.id)
    now = datetime.now()
    month = f"{MONTHS[now.month - 1]} {now.year}"
    bot.send_message(
        message.chat.id,
        f"📅 {month}\n\n"
        f"Доходы: {format_money(income)} ₽\n"
        f"Расходы: {format_money(expense)} ₽\n"
        f"Итог: {format_money(total)} ₽",
        reply_markup=main_keyboard(),
    )


@bot.message_handler(content_types=["text"])
def handle_text(message: types.Message):
    text = message.text.strip()
    user_id = message.from_user.id

    if text.startswith(("+", "−", "-")) and not text.startswith("/"):
        kind = "income" if text.startswith("+") else "expense"
        amount, category = parse_record(text[1:])
        if amount is None:
            bot.reply_to(message, "Не понял сумму. Пример: `+1500 зарплата`", parse_mode="Markdown")
            return
        category = add_transaction(user_id, kind, amount, category)
        pending.pop(user_id, None)
        sign = "+" if kind == "income" else "-"
        bot.send_message(
            message.chat.id,
            f"Записал: {sign}{format_money(amount)} ₽ — {category}\n"
            f"Баланс: {format_money(get_balance(user_id))} ₽",
            reply_markup=main_keyboard(),
        )
        return

    if user_id in pending:
        amount, category = parse_record(text)
        if amount is None:
            bot.reply_to(message, "Введи сумму и категорию, например: `1500 еда`", parse_mode="Markdown")
            return
        kind = pending.pop(user_id)
        category = add_transaction(user_id, kind, amount, category)
        sign = "+" if kind == "income" else "-"
        bot.send_message(
            message.chat.id,
            f"Записал: {sign}{format_money(amount)} ₽ — {category}\n"
            f"Баланс: {format_money(get_balance(user_id))} ₽",
            reply_markup=main_keyboard(),
        )
        return

    bot.send_message(
        message.chat.id,
        "Не понял. Нажми кнопку или напиши `+1000 зарплата` / `-200 еда`.",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


if __name__ == "__main__":
    print("Бот запущен")
    while True:
        try:
            bot.infinity_polling(
                skip_pending=True,
                timeout=20,
                long_polling_timeout=10,
                logger_level=logging.CRITICAL,
            )
        except KeyboardInterrupt:
            print("Бот остановлен")
            break
        except Exception as e:
            print(f"Связь с Telegram оборвалась, переподключаюсь через 3 сек: {e}")
            time.sleep(3)
