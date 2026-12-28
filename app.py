"""
Дашборд "Армянский шашлык".

Запуск:
    streamlit run app.py

Что исправлено по сравнению с прошлой версией:
  1. НЕТ page_icon и НЕТ st.form — если вы всё ещё видите "оле" и "Один параметр",
     значит запущен другой файл/процесс (см. блок "Отладка" в сайдбаре).
  2. Период хранится в st.session_state, виджеты привязаны к ключам БЕЗ value=
     и читаются как возвращаемое значение, а не из session_state.
  3. Дубли заказов удаляются только ПОЛНЫЕ. Строки с повторным order_id
     не выбрасываются, а показываются с суммой (раньше они молча удалялись).
  4. Числа разбираются с пробелами/NBSP/₽/запятой, даты — без путаницы день/месяц.
  5. Даты, которые не удалось разобрать, видны в "Диагностике", а не исчезают.
  6. Позиции не дедуплицируются по (заказ, блюдо) — это могли быть две порции.
"""

from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import gspread
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import yaml

import data_utils as u

BASE = Path(__file__).resolve().parent
CFG_PATH = BASE / "config.yaml"

# Версия сборки: видна в сайдбаре внизу. По ней сразу понятно, какой файл запущен.
APP_VERSION = "сборка 2026-12-28.7"

# Если файл обновили, а сессия осталась — данные в памяти старые.
# Сбрасываем их принудительно, чтобы не смотреть на цифры прошлой версии.
if st.session_state.get("_build") != APP_VERSION:
    st.session_state["_build"] = APP_VERSION
    st.session_state["data_loaded"] = False

# --------------------------------------------------------------------------- #
#  Конфиг
# --------------------------------------------------------------------------- #
def _secrets():
    """
    Возвращает st.secrets, только если файл секретов реально существует.

    Иначе Streamlit на КАЖДОЕ обращение печатает красную ошибку
    «No secrets found» — и она же ломает set_page_config, потому что
    считается первой командой страницы.
    """
    for folder in (Path.home() / ".streamlit", Path.cwd() / ".streamlit", BASE / ".streamlit"):
        if (folder / "secrets.toml").exists():
            return st.secrets
    return None


def load_config() -> dict:
    """
    Локально — config.yaml. В облаке — Streamlit Secrets (файла там нет).
    Секреты имеют приоритет, чтобы на сервере не держать пароли в репозитории.
    """
    raw = None
    sec = _secrets()
    if sec is not None:
        try:
            if "config" in sec:
                raw = dict(sec["config"])
        except Exception:                                 # noqa: BLE001
            raw = None
    if raw is None:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            raw = yaml.safe_load(f)
    return u.resolve_config(raw)


def google_client():
    """Клиент Google: из секретов (облако) или из файла ключа (локально)."""
    import gspread

    sec = _secrets()
    if sec is not None:
        try:
            if "gcp_service_account" in sec:
                return gspread.service_account_from_dict(dict(sec["gcp_service_account"]))
        except Exception:                                 # noqa: BLE001
            pass

    creds = Path(CFG["credentials_file"])
    if not creds.is_absolute():
        creds = BASE / creds
    if not creds.exists():
        raise FileNotFoundError(
            f"Не найден файл ключа сервисного аккаунта: {creds}\n"
            "Положите credentials.json рядом с app.py или укажите полный путь "
            "в config.yaml → credentials_file."
        )
    return gspread.service_account(filename=str(creds))


try:
    CFG = load_config()
except FileNotFoundError:
    st.error(f"Не найден файл настроек: {CFG_PATH}")
    st.info("Скопируйте config.yaml.example в config.yaml и заполните два поля: "
            "spreadsheet_id и credentials_file.")
    st.stop()
except u.ConfigError as exc:
    st.error("Проблема с config.yaml")
    st.code(str(exc), language="text")
    st.stop()
except Exception as exc:                                  # noqa: BLE001
    st.error(f"Ошибка чтения config.yaml: {exc}")
    st.stop()

COLS: dict = dict(CFG["columns"])
D_DATE = D_TOTAL = D_CASH = D_CARD = D_SRC = D_OID = D_DISH = D_QTY = D_ISUM = ""


def refresh_cols(cols: dict) -> None:
    """Обновляет глобальные имена колонок (их может поправить автоподбор)."""
    global COLS, D_DATE, D_TOTAL, D_CASH, D_CARD, D_SRC, D_OID, D_DISH, D_QTY, D_ISUM
    COLS = dict(cols)
    D_DATE = COLS["date"]
    D_TOTAL = COLS["total"]
    D_CASH = COLS["cash"]
    D_CARD = COLS["card"]
    D_SRC = COLS["source"]
    D_OID = COLS["order_id"]
    D_DISH = COLS["dish"]
    D_QTY = COLS["qty"]
    D_ISUM = COLS["item_sum"]


refresh_cols(COLS)

# Название задаётся в config.yaml. Пустое — значит нейтральный заголовок.
TITLE = str(CFG.get("client_name") or "").strip() or "Дашборд продаж"

# ВАЖНО: page_icon здесь не задаём. Именно он раньше вылезал в сайдбар как "оле".
st.set_page_config(page_title=TITLE, layout="wide")

# Оформление: крупные жирные цифры в карточках и аккуратная таблица оплат.
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;800&display=swap');

html, body, [class*="css"] {
    font-family: 'Inter', -apple-system, 'Segoe UI', Roboto, sans-serif;
}
.stApp { background: #f5f6f8; }
.block-container { padding-top: 1.6rem; padding-bottom: 3rem; max-width: 1500px; }

[data-testid="stSidebar"] { background: #ffffff; border-right: 1px solid #e8eaee; }

h1 { font-weight: 800; letter-spacing: -0.03em; }
h2, h3 { font-weight: 700; letter-spacing: -0.02em; }

[data-testid="stMetric"] {
    background: #ffffff;
    border: 1px solid #e8eaee;
    border-radius: 16px;
    padding: 18px 20px;
    box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
}
[data-testid="stMetricValue"] { font-weight: 800; font-size: 2rem; }
[data-testid="stMetricLabel"] { font-size: .95rem; color: #5b6472; }

.stButton > button { border-radius: 10px; font-weight: 600; }
div[data-testid="stExpander"] { border: 1px solid #e8eaee; border-radius: 12px; }
hr { margin: 1.2rem 0; border-color: #e8eaee; }

.paytable { width: 100%; border-collapse: collapse; font-size: 1rem; margin-top: 4px; }
.paytable th { text-align: left; padding: 10px 12px; border-bottom: 2px solid #e8eaee;
               color: #5b6472; font-weight: 600; }
.paytable th.num, .paytable td.num { text-align: right; font-variant-numeric: tabular-nums; }
.paytable td { padding: 10px 12px; border-bottom: 1px solid #f1f2f4; }
.paytable th:first-child, .paytable td:first-child { width: 44%; }
.paytable th.num, .paytable td.num { width: 28%; white-space: nowrap; }
.paytable tr.total td { font-weight: 800; background: #edeff2; border-top: 2px solid #e8eaee; }
.grid { width: 100%; border-collapse: collapse; font-size: .92rem; }
.grid th { text-align: right; padding: 7px 8px; border-bottom: 2px solid #e8eaee;
           color: #5b6472; font-weight: 600; white-space: nowrap; }
.grid th:first-child { text-align: left; }
.grid td { text-align: right; padding: 7px 8px; border-bottom: 1px solid #f1f2f4;
           white-space: nowrap; font-variant-numeric: tabular-nums; }
.grid td:first-child { text-align: left; white-space: normal; }
.grid tr.total td { background: #edeff2; font-weight: 800; border-bottom: none; }
</style>
""", unsafe_allow_html=True)

WEEKDAYS = {0: "Пн", 1: "Вт", 2: "Ср", 3: "Чт", 4: "Пт", 5: "Сб", 6: "Вс"}

# Единый стиль графиков: пастельная палитра, без рамок и лишних сеток.
PALETTE = ["#9DBFA5", "#E3B0A0", "#A6C1DD", "#EBD3A8", "#C4B7D4", "#A9D6CB", "#D6C3AC"]
WEEKDAY_COLOR = "#9DBFA5"
WEEKEND_COLOR = "#E3B0A0"

CHART_H = 380


def chart_layout(fig, title: str = "", height: int = CHART_H, legend: bool = False):
    """Компактные размеры, чтобы заголовок и подписи влезали целиком."""
    fig.update_layout(
        title=dict(text=title, x=0, xanchor="left",
                   font=dict(size=15, color="#1F2937")),
        height=height,
        margin=dict(t=64, b=24, l=8, r=16),
        showlegend=legend,
        legend=dict(orientation="h", yanchor="bottom", y=1.0, x=0,
                    bgcolor="rgba(0,0,0,0)"),
    )
    return fig


try:
    import plotly.io as pio

    pio.templates["armdash"] = go.layout.Template(layout=dict(
        font=dict(family="Inter, Segoe UI, Roboto, sans-serif", size=12, color="#374151"),
        colorway=PALETTE,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        margin=dict(t=64, b=24, l=8, r=16),
        hoverlabel=dict(bgcolor="white", font_size=12, bordercolor="#e8eaee"),
        xaxis=dict(gridcolor="#f0f1f3", zeroline=False, linecolor="#e8eaee",
                   tickfont=dict(size=11)),
        yaxis=dict(gridcolor="#f0f1f3", zeroline=False, linecolor="#e8eaee",
                   tickfont=dict(size=11)),
        legend=dict(orientation="h", yanchor="bottom", y=1.0, x=0),
    ))
    pio.templates.default = "plotly_white+armdash"
except Exception:                                          # noqa: BLE001
    pass


def money(x: float) -> str:
    return f"{x:,.0f} ₽".replace(",", " ")


def money_str(value) -> str:
    """Рубли без копеек, с пробелами между разрядами. Прочерк оставляем как есть."""
    try:
        return money(float(value))
    except (TypeError, ValueError):
        return str(value)


def int_str(value) -> str:
    """Целое с пробелами между разрядами, без дробной части."""
    try:
        return f"{float(value):,.0f}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def html_table(headers: list[str], rows: list[tuple[list[str], bool]]) -> str:
    """Простая таблица с подсветкой итоговой строки — одинаково на компьютере и телефоне."""
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = ""
    for cells, is_total in rows:
        cls = " class='total'" if is_total else ""
        body += f"<tr{cls}>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
    return (f"<table class='grid'><thead><tr>{head}</tr></thead>"
            f"<tbody>{body}</tbody></table>")


# --------------------------------------------------------------------------- #
#  Авторизация
# --------------------------------------------------------------------------- #
if "logged_in" not in st.session_state:
    st.session_state.logged_in = False

if not st.session_state.logged_in:
    st.markdown(f"<h1 style='text-align:center'>{TITLE}</h1>", unsafe_allow_html=True)
    _, mid, _ = st.columns([1, 2, 1])
    with mid:
        user = st.text_input("Логин")
        pwd = st.text_input("Пароль", type="password")
        st.caption("Логин и пароль — латиницей, строчными буквами, без пробелов.")

        def _same(a, b) -> bool:
            """Сравнение без учёта регистра и случайных пробелов по краям."""
            return str(a).strip().lower() == str(b).strip().lower()

        if st.button("Войти", type="primary", use_container_width=True):
            if _same(user, CFG["login"]) and _same(pwd, CFG["password"]):
                st.session_state.logged_in = True
                st.rerun()
            else:
                st.error("Неверный логин или пароль")
                if str(user).strip().lower() == str(CFG["login"]).strip().lower():
                    st.caption(f"Логин верный, значит дело в пароле. "
                               f"Проверьте, что введено ровно {len(str(CFG['password']))} символов "
                               f"и нет пробела в конце.")
    st.stop()


# --------------------------------------------------------------------------- #
#  Загрузка данных
# --------------------------------------------------------------------------- #
def _read_sheet(sh, title: str) -> pd.DataFrame:
    """
    Читаем ТОЛЬКО get_all_values().

    get_all_records() прогоняет значения через numericise и трактует запятую как
    разделитель тысяч: ячейка «899,1» превращается в 8991 — сумма вырастает в 10 раз.
    Сырые строки разбирает наш parse_money, который запятую понимает правильно.
    """
    values = sh.worksheet(title).get_all_values()
    if not values:
        return pd.DataFrame()
    headers = [str(c).strip() for c in values[0]]
    return pd.DataFrame(values[1:], columns=headers)


def fetch_raw() -> tuple[pd.DataFrame, pd.DataFrame]:
    import gspread

    # Названия листов могут не дойти из Secrets — подставляем те, что создаёт приёмник.
    sheet_orders = CFG["sheets"].get("orders") or "Заказы"
    sheet_items = CFG["sheets"].get("items") or "Позиции"

    gc = google_client()
    sh = gc.open_by_key(CFG["spreadsheet_id"])

    try:
        orders_raw = _read_sheet(sh, sheet_orders)
    except gspread.WorksheetNotFound:
        raise ValueError(
            f"Лист «{sheet_orders}» не найден. Есть листы: {[w.title for w in sh.worksheets()]}"
        ) from None
    if orders_raw.empty:
        raise ValueError(f"Лист «{sheet_orders}» пуст")

    if not sheet_items:
        items_raw = pd.DataFrame(columns=list(orders_raw.columns))
    else:
        try:
            items_raw = _read_sheet(sh, sheet_items)
        except gspread.WorksheetNotFound:
            raise ValueError(
                f"Лист «{sheet_items}» не найден. Есть листы: {[w.title for w in sh.worksheets()]}"
            ) from None
    return orders_raw, items_raw


def do_load() -> None:
    """Читает таблицу, чистит и складывает результат в session_state."""
    with st.spinner("Читаю Google Sheets…"):
        orders_raw, items_raw = fetch_raw()
        cols, notes = u.auto_map_columns(orders_raw, items_raw, COLS)
        orders, o_info = u.prepare_orders(orders_raw, cols)
        items, i_info = u.prepare_items(items_raw, cols)
        items, dates_note = u.attach_dates_from_orders(items, orders, cols)
        if dates_note:
            i_info["dates_note"] = dates_note
            i_info["has_date"] = cols["date"] in items.columns

    st.session_state.cols = cols
    st.session_state.col_notes = notes
    st.session_state.orders_df = orders
    st.session_state.items_df = items
    st.session_state.orders_raw = orders_raw
    st.session_state.items_raw = items_raw
    st.session_state.o_info = o_info
    st.session_state.i_info = i_info
    st.session_state.loaded_at = datetime.now()
    st.session_state.data_loaded = True


if not st.session_state.get("data_loaded"):
    try:
        do_load()
    except Exception as exc:                              # noqa: BLE001
        st.error(f"Ошибка загрузки данных: {exc}")
        with st.expander("Подробности"):
            st.exception(exc)
        st.stop()

if st.session_state.get("cols"):
    refresh_cols(st.session_state["cols"])

orders: pd.DataFrame = st.session_state.orders_df
items: pd.DataFrame = st.session_state.items_df
orders_raw: pd.DataFrame = st.session_state.orders_raw
items_raw: pd.DataFrame = st.session_state.items_raw
O_INFO: dict = st.session_state.o_info
I_INFO: dict = st.session_state.i_info
COL_NOTES: list[str] = st.session_state.get("col_notes") or []

# --------------------------------------------------------------------------- #
#  Дубли: приложение НЕ должно молча выкидывать крупную сумму.
#  Показываем её и даём переключатель «как в Excel».
# --------------------------------------------------------------------------- #
ORDERS_CLEAN: pd.DataFrame = orders
DUP_ROWS: pd.DataFrame = O_INFO.get("dup_rows")
if DUP_ROWS is None:
    DUP_ROWS = orders.iloc[0:0]
DUP_SUM = float(O_INFO.get("full_dup_sum", 0.0))

if ORDERS_CLEAN.empty or ORDERS_CLEAN[D_DATE].isna().all():
    st.error("В таблице нет ни одной распознанной даты. Проверьте колонку "
             f"«{D_DATE}» — она должна содержать даты, а не текст.")
    st.stop()

# дубли — копии существующих строк, поэтому диапазон дат от них не меняется
DATA_MIN: date = ORDERS_CLEAN[D_DATE].min().date()
DATA_MAX: date = ORDERS_CLEAN[D_DATE].max().date()


def _clamp(value: date) -> date:
    return min(max(value, DATA_MIN), DATA_MAX)


MONTH_RU = ["", "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
            "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]

PERIODS = pd.period_range(DATA_MIN, DATA_MAX, freq="M")
MONTH_LABELS = [f"{MONTH_RU[p.month]} {p.year}" for p in PERIODS]

PREV_MONTH = "◀  предыдущий месяц"
NEXT_MONTH = "следующий месяц  ▶"
MONTH_OPTIONS = [PREV_MONTH] + MONTH_LABELS + [NEXT_MONTH]


def month_index(d: date) -> int:
    for i, p in enumerate(PERIODS):
        if p.start_time.date() <= d <= p.end_time.date():
            return i
    return 0


def set_period(start: date, end: date) -> None:
    """Колбэк кнопок. Меняет состояние ДО отрисовки виджетов."""
    st.session_state["d1"] = _clamp(start)
    st.session_state["d2"] = _clamp(end)
    st.session_state["month_pick"] = MONTH_LABELS[month_index(st.session_state["d1"])]


def pick_month() -> None:
    """Выбор элемента списка. Стрелки — прямо в списке, чтобы на телефоне не разваливалось."""
    value = st.session_state["month_pick"]
    if value == PREV_MONTH:
        shift_month(-1)
    elif value == NEXT_MONTH:
        shift_month(1)
    else:
        i = MONTH_LABELS.index(value)
        p = PERIODS[i]
        set_period(p.start_time.date(), p.end_time.date())
    # возвращаем подпись на текущий месяц, чтобы список не «залипал» на стрелке
    st.session_state["month_pick"] = MONTH_LABELS[month_index(st.session_state["d1"])]


def shift_month(delta: int) -> None:
    """Кнопки ◀ ▶ — сдвиг на месяц. Никакого скролла календаря не нужно."""
    i = max(0, min(len(PERIODS) - 1, month_index(st.session_state["d1"]) + delta))
    p = PERIODS[i]
    set_period(p.start_time.date(), p.end_time.date())


def normalize_period() -> None:
    """Колбэк календарей: если «С» позже «По» — меняем местами ДО перерисовки."""
    a, b = st.session_state.get("d1"), st.session_state.get("d2")
    if isinstance(a, date) and isinstance(b, date) and a > b:
        st.session_state["d1"], st.session_state["d2"] = b, a
    if "month_pick" in st.session_state:
        st.session_state["month_pick"] = MONTH_LABELS[month_index(st.session_state["d1"])]


# Первый запуск сессии: d1/d2 ещё не существуют. Ставим их ДО того,
# как их прочитает инициализация month_pick (иначе KeyError на первом рендере).
# Если дата вышла за пределы данных — ПОДРЕЗАЕМ её, а не сбрасываем весь диапазон:
# иначе выбор сентября (01.09) откатывался на весь период.
for _key, _default in (("d1", DATA_MIN), ("d2", DATA_MAX)):
    _current = st.session_state.get(_key)
    if not isinstance(_current, date):
        st.session_state[_key] = _default
    else:
        st.session_state[_key] = _clamp(_current)

if "month_pick" not in st.session_state:
    st.session_state["month_pick"] = MONTH_LABELS[month_index(st.session_state["d1"])]


# --------------------------------------------------------------------------- #
#  Сайдбар
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.title(TITLE)
    page = st.radio("Раздел", ["Основные показатели", "Источники", "Ассортимент",
                               "Диагностика", "Фудкост", "Кредиторская задолженность",
                               "Персонал"])

    include_dups = False
    if len(DUP_ROWS):
        st.markdown("---")
        include_dups = st.checkbox(
            f"Учитывать строки-дубли: {len(DUP_ROWS)} шт на {money(DUP_SUM)}",
            value=False,
            help="Это строки, полностью совпадающие с другими по всем колонкам. "
                 "С выключенным флажком они не входят в расчёт (рекомендуется). "
                 "Включите, чтобы получить сумму как в сводной Excel.",
        )
        orders = (pd.concat([ORDERS_CLEAN, DUP_ROWS], ignore_index=True)
                  if include_dups else ORDERS_CLEAN)
    else:
        orders = ORDERS_CLEAN

    # инициализация d1/d2 уже сделана выше, до month_pick

    st.markdown("---")
    st.markdown("### Период")

    st.selectbox("Месяц", MONTH_OPTIONS, key="month_pick", on_change=pick_month)

    # «Вчера» — последний день с данными (вчера или ближайший прошедший)
    yesterday = min(DATA_MAX, max(DATA_MIN, date.today() - timedelta(days=1)))

    r1 = st.columns(2)
    r1[0].button("Вчера", on_click=set_period, args=(yesterday, yesterday),
                 use_container_width=True, type="primary")
    r1[1].button("Всё", on_click=set_period, args=(DATA_MIN, DATA_MAX),
                 use_container_width=True)

    r2 = st.columns(2)
    r2[0].button("7 дней", on_click=set_period, args=(DATA_MAX - timedelta(days=6), DATA_MAX),
                 use_container_width=True)
    r2[1].button("30 дней", on_click=set_period, args=(DATA_MAX - timedelta(days=29), DATA_MAX),
                 use_container_width=True)

    start_d, end_d = st.session_state["d1"], st.session_state["d2"]
    st.info(f"Данные за: {start_d:%d.%m.%Y} — {end_d:%d.%m.%Y}")

    with st.expander("Точные даты"):
        st.caption("Если нужен кусок месяца, а не месяц целиком.")
        st.date_input("С", key="d1", min_value=DATA_MIN, max_value=DATA_MAX,
                      on_change=normalize_period)
        st.date_input("По", key="d2", min_value=DATA_MIN, max_value=DATA_MAX,
                      on_change=normalize_period)

    start_d, end_d = st.session_state["d1"], st.session_state["d2"]

    st.caption(
        f"Заказы: {O_INFO['rows_raw']} → {O_INFO['rows_after']} "
        f"(полных дублей: {O_INFO.get('full_dup_rows', 0)})"
    )
    st.caption(
        f"Позиции: {I_INFO['rows_raw']} → {I_INFO['rows_after']} "
        f"(полных дублей: {I_INFO.get('full_dup_rows', 0)})"
    )
    if O_INFO.get("order_id_dropped_sum", 0) > 0:
        st.warning(
            f"Повторяющиеся номера заказов: {O_INFO['order_id_conflict_rows']} строк "
            f"на {money(O_INFO['order_id_dropped_sum'])}. НЕ удалены — смотрите «Диагностику»."
        )
    if any("НЕ найдена" in n for n in COL_NOTES):
        st.error("Какие-то колонки не найдены — часть цифр будет нулевой. "
                 "Смотрите «Диагностика» → «Конфиг и колонки».")

    st.markdown("---")
    if st.button("Обновить данные", use_container_width=True):
        st.session_state.data_loaded = False
        for k in ("orders_df", "items_df", "orders_raw", "items_raw", "o_info", "i_info"):
            st.session_state.pop(k, None)
        st.rerun()

    if st.button("Выйти", use_container_width=True):
        # не трогаем ключи виджетов (d1/d2) — Streamlit это запрещает после отрисовки
        st.session_state.logged_in = False
        st.session_state.data_loaded = False
        st.rerun()

    with st.expander("Отладка"):
        st.caption("Сверьте это с файлом, который правите.")
        st.code(f"config: {CFG_PATH}")
        st.code(f"файл: {__file__}")
        st.code(f"изменён: {datetime.fromtimestamp(os.path.getmtime(__file__)):%d.%m.%Y %H:%M:%S}")
        st.code(f"md5: {hashlib.md5(Path(__file__).read_bytes()).hexdigest()[:16]}")
        st.code(f"streamlit: {st.__version__}")
        st.code(f"загружено: {st.session_state.loaded_at:%d.%m.%Y %H:%M:%S}")

    st.caption(APP_VERSION)

# --------------------------------------------------------------------------- #
#  Фильтрация по периоду
# --------------------------------------------------------------------------- #
d1, d2 = start_d, end_d
TS1, TS2 = pd.Timestamp(d1), pd.Timestamp(d2)
NUM_DAYS = (d2 - d1).days + 1

o_period = orders[orders[D_DATE].between(TS1, TS2)].copy()
if D_SRC in o_period.columns:
    o_sales = o_period[o_period[D_SRC] != "списание"]
    o_write = o_period[o_period[D_SRC] == "списание"]
else:
    o_sales, o_write = o_period, o_period.iloc[0:0]

ITEMS_HAVE_DATE = bool(I_INFO.get("has_date", D_DATE in items.columns))
if ITEMS_HAVE_DATE:
    i_period = items[items[D_DATE].between(TS1, TS2)].copy()
else:
    i_period = items.copy()

# предыдущий период такой же длины — для дельт
PREV_TS2 = TS1 - pd.Timedelta(days=1)
PREV_TS1 = PREV_TS2 - pd.Timedelta(days=NUM_DAYS - 1)
o_prev = orders[orders[D_DATE].between(PREV_TS1, PREV_TS2)]
if D_SRC in o_prev.columns:
    o_prev = o_prev[o_prev[D_SRC] != "списание"]


def delta(cur: float, prev: float) -> str | None:
    if not prev:
        return None
    return f"{(cur - prev) / abs(prev) * 100:+.1f}% к пред. периоду"


# --------------------------------------------------------------------------- #
#  Страницы
# --------------------------------------------------------------------------- #
def page_overview() -> None:
    st.header("Основные показатели")
    st.caption(f"Период: {d1:%d.%m.%Y} — {d2:%d.%m.%Y} · дней: {NUM_DAYS} · "
               f"пересчитано {datetime.now():%H:%M:%S}")

    rev = float(o_sales[D_TOTAL].sum())
    cnt = int(o_sales[D_OID].nunique()) if D_OID in o_sales else len(o_sales)
    avg = rev / cnt if cnt else 0.0
    woff = float(o_write[D_TOTAL].sum()) if len(o_write) else 0.0
    cash = float(o_sales[D_CASH].sum()) if D_CASH in o_sales else 0.0
    card = float(o_sales[D_CARD].sum()) if D_CARD in o_sales else 0.0

    prev_rev = float(o_prev[D_TOTAL].sum())
    prev_cnt = int(o_prev[D_OID].nunique()) if D_OID in o_prev else len(o_prev)
    prev_avg = prev_rev / prev_cnt if prev_cnt else 0.0

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Выручка", money(rev), delta(rev, prev_rev))
    c2.metric("Заказы", f"{cnt:,}".replace(",", " "), delta(cnt, prev_cnt))
    c3.metric("Средний чек", money(avg), delta(avg, prev_avg))
    c4.metric("Списания", money(woff), delta_color="inverse")
    st.markdown("---")

    # --- выручка по дням (со всеми днями, включая нулевые) ------------------
    daily = (o_sales.groupby(o_sales[D_DATE].dt.date)[D_TOTAL].sum()
             .reindex(pd.date_range(d1, d2, freq="D").date, fill_value=0.0)
             .reset_index())
    daily.columns = ["Дата", "Сумма"]
    daily["Подпись"] = [f"{d:%d.%m.%y} ({WEEKDAYS[d.weekday()]})" for d in daily["Дата"]]
    daily["Цвет"] = [WEEKEND_COLOR if d.weekday() >= 5 else WEEKDAY_COLOR for d in daily["Дата"]]

    # подписи на каждом столбце читаются только пока столбцов немного
    show_text = len(daily) <= 45
    fig = go.Figure(go.Bar(
        x=daily["Подпись"], y=daily["Сумма"],
        text=[money(v) for v in daily["Сумма"]] if show_text else None,
        textposition="outside" if show_text else "none", cliponaxis=False,
        marker_color=daily["Цвет"], marker_line_width=0,
        hovertemplate="Дата: %{x}<br>Выручка: %{y:,.0f} ₽<extra></extra>",
    ))
    fig.update_layout(xaxis_tickangle=45, hovermode="x unified", yaxis_title="Сумма",
                      yaxis_tickformat=",.0f", bargap=0.35)
    chart_layout(fig, "Выручка по дням", height=420)
    st.plotly_chart(fig, use_container_width=True)

    # --- выручка по месяцам (тренд) -----------------------------------------
    st.markdown("### Выручка по месяцам (тренд)")
    dm = daily.copy()
    dm["Месяц"] = [d.strftime("%Y-%m") for d in dm["Дата"]]
    monthly = (dm.groupby("Месяц")
               .agg(Выручка=("Сумма", "sum"), Дней=("Сумма", "count"))
               .reset_index())
    monthly["Ср. в день"] = monthly["Выручка"] / monthly["Дней"].replace(0, float("nan"))
    monthly["Δ к пред., %"] = monthly["Выручка"].pct_change() * 100

    mcolors = []
    for i, row in monthly.iterrows():
        if i == 0:
            mcolors.append("#607D8B")
        elif pd.notna(row["Δ к пред., %"]) and row["Δ к пред., %"] < 0:
            mcolors.append("#C62828")
        else:
            mcolors.append("#2E7D32")

    fig_m = go.Figure(go.Bar(
        x=monthly["Месяц"], y=monthly["Выручка"],
        text=[money(v) for v in monthly["Выручка"]],
        textposition="outside", cliponaxis=False,
        marker_color=mcolors, marker_line_width=0,
        customdata=[f"{v:+.1f}%" if pd.notna(v) else "—" for v in monthly["Δ к пред., %"]],
        hovertemplate="%{x}<br>Выручка: %{y:,.0f} ₽<br>Δ к пред. мес.: %{customdata}<extra></extra>",
    ))
    fig_m.update_layout(yaxis_title="Выручка", yaxis_tickformat=",.0f", hovermode="x unified")
    chart_layout(fig_m, "Выручка по месяцам (красный — спад, зелёный — рост)", height=360)
    st.plotly_chart(fig_m, use_container_width=True)

    tbm = monthly.copy()
    tbm["Выручка"] = [money_str(v) for v in tbm["Выручка"]]
    tbm["Ср. в день"] = [money_str(v) for v in tbm["Ср. в день"]]
    tbm["Δ к пред., %"] = [f"{v:+.1f}%" if pd.notna(v) else "—" for v in tbm["Δ к пред., %"]]
    st.dataframe(tbm, use_container_width=True, hide_index=True)
    st.caption("Спад виден по столбцу «Δ к пред., %» и по красным столбцам. "
               "Текущий (неполный) месяц по сумме ниже — сравнивайте по «Ср. в день».")

    # --- накопленная выручка по рабочим дням (без выходных — честное сравнение) ---
    st.markdown("### Накопленная выручка по рабочим дням")
    dk = daily.copy()
    dk["Месяц"] = [d.strftime("%Y-%m") for d in dk["Дата"]]
    dk["Вых."] = [d.weekday() >= 5 for d in dk["Дата"]]
    dk = dk[~dk["Вых."]].copy()
    dk["Раб.день"] = dk.groupby("Месяц").cumcount() + 1
    dk["Накопл."] = dk.groupby("Месяц")["Сумма"].cumsum()

    months = sorted(dk["Месяц"].unique())
    gray = ["#B0BEC5", "#90A4AE", "#78909C", "#607D8B", "#546E7A", "#455A64"]
    _MONTH_RU = {"01": "янв", "02": "фев", "03": "мар", "04": "апр", "05": "май", "06": "июн",
                 "07": "июл", "08": "авг", "09": "сен", "10": "окт", "11": "ноя", "12": "дек"}
    fig_c = go.Figure()
    annotations = []
    for i, m in enumerate(months):
        sub = dk[dk["Месяц"] == m]
        is_last = (i == len(months) - 1)
        fig_c.add_trace(go.Scatter(
            x=sub["Раб.день"], y=sub["Накопл."],
            mode="lines+markers", name=m,
            line=dict(width=3.5 if is_last else 1.5,
                      color="#C62828" if is_last else gray[i % len(gray)]),
            marker=dict(size=4 if is_last else 3),
            hovertemplate="%{fullData.name}<br>%{x}-й раб. день: %{y:,.0f} ₽<extra></extra>",
        ))
        # подпись линии у последней точки
        last_day = int(sub["Раб.день"].max())
        last_val = float(sub.loc[sub["Раб.день"] == last_day, "Накопл."].iloc[0])
        label = _MONTH_RU.get(m[5:7], m)
        annotations.append(dict(
            x=last_day, y=last_val, text=label,
            showarrow=False, xanchor="left", xshift=8,
            font=dict(size=12, color="#C62828" if is_last else "#455A64",
                      family="Segoe UI, Roboto, sans-serif"),
        ))
    fig_c.update_layout(annotations=annotations, xaxis_title="Рабочий день месяца (без выходных)",
                        yaxis_title="Накопленная выручка",
                        yaxis_tickformat=",.0f", hovermode="x unified")
    chart_layout(fig_c, "Накопленная выручка по рабочим дням: месяц к месяцу", height=400)
    st.plotly_chart(fig_c, use_container_width=True)
    st.caption("Выходные убраны — месяцы сравниваются честно (рабочий день с рабочим днём). "
               "Если линия текущего месяца идёт ниже прошлых — это спад по рабочим дням, "
               "без искажения выходными.")

    cl, cr = st.columns(2)
    with cl:
        if D_SRC in o_sales.columns and len(o_sales):
            src = o_sales.groupby(D_SRC)[D_TOTAL].sum().reset_index()
            pie = px.pie(src, values=D_TOTAL, names=D_SRC, hole=0.4, title="Источники")
            pie.update_traces(hovertemplate="%{label}: %{value:,.0f} ₽ (%{percent})<extra></extra>")
            st.plotly_chart(pie, use_container_width=True)
    with cr:
        # Пять независимых способов. «Прочие» — это не оплата, а остаток:
        # выручка минус всё, что реально зафиксировано.
        # Яндекс и Наланч — отдельные способы; пока интеграции нет, там нули.
        pay_rows: list[tuple[str, float]] = [("Наличные", cash), ("Карта", card)]

        for label in ("Яндекс", "Наланч"):
            col = next((c for c in o_sales.columns
                        if label.lower() in str(c).lower()), None)
            value = float(u.parse_money(o_sales[col]).fillna(0).sum()) if col else 0.0
            pay_rows.append((label, value))

        known = sum(v for _, v in pay_rows)
        pay_rows.append(("Прочие (без оплаты)", rev - known))

        pay = pd.DataFrame(pay_rows, columns=["Способ оплаты", "Сумма"])
        pay = pd.concat(
            [pay, pd.DataFrame([{"Способ оплаты": "ИТОГО", "Сумма": pay["Сумма"].sum()}])],
            ignore_index=True,
        )
        pay["Доля от выручки"] = pay["Сумма"] / rev if rev else 0.0

        st.markdown("**Способы оплаты**")
        body = ""
        for i, row in pay.iterrows():
            cls = " class='total'" if i == len(pay) - 1 else ""
            amount = f"{row['Сумма']:,.0f}".replace(",", " ")
            share = f"{row['Доля от выручки']:.1%}"
            body += (f"<tr{cls}><td>{row['Способ оплаты']}</td>"
                     f"<td class='num'>{amount} ₽</td>"
                     f"<td class='num'>{share}</td></tr>")
        st.markdown(
            "<table class='paytable'><thead><tr><th>Способ оплаты</th>"
            "<th class='num'>Сумма, ₽</th><th class='num'>Доля от выручки</th></tr></thead>"
            f"<tbody>{body}</tbody></table>",
            unsafe_allow_html=True,
        )
        st.caption("Яндекс и Наланч появятся отдельными строками, когда подключим "
                   "интеграцию с агрегаторами. «Прочие» — заказы без пробитого чека, "
                   "они добивают сумму до выручки.")

    # --- среднее по дням недели --------------------------------------------
    st.markdown("### Среднее по дням недели")
    all_days = pd.date_range(d1, d2, freq="D")
    day_counts = {dow: sum(1 for x in all_days if x.weekday() == dow) for dow in range(7)}
    by_day = (o_sales.assign(_dow=o_sales[D_DATE].dt.dayofweek)
              .groupby("_dow")[D_TOTAL].sum().reindex(range(7), fill_value=0.0))
    by_day = pd.DataFrame({
        "День": [WEEKDAYS[i] for i in range(7)],
        "Сумма": by_day.values,
        "Дней": [day_counts[i] for i in range(7)],
    })
    by_day["Среднее"] = (by_day["Сумма"] /
                         by_day["Дней"].astype(float).replace(0.0, float("nan"))).fillna(0.0)
    fig_day = go.Figure(go.Bar(
        x=by_day["День"], y=by_day["Среднее"], text=[money(v) for v in by_day["Среднее"]],
        textposition="outside", marker_color="#2196F3",
        hovertemplate="%{x}: %{y:,.0f} ₽<extra></extra>",
    ))
    fig_day.update_layout(yaxis_title="Сумма", yaxis_tickformat=",.0f", hovermode="x unified")
    chart_layout(fig_day, "Средняя выручка по дням недели", height=360)
    st.plotly_chart(fig_day, use_container_width=True)

    # --- среднее по часам ---------------------------------------------------
    if "Открыт" in o_sales.columns and len(o_sales):
        st.markdown("### Среднее по времени суток")
        hours = u.parse_dates(o_sales["Открыт"], normalize=False).dt.hour
        by_hour = (o_sales.assign(_h=hours).dropna(subset=["_h"])
                   .groupby("_h")[D_TOTAL].sum().reindex(range(24), fill_value=0.0))
        by_hour = pd.DataFrame({"Час": by_hour.index, "Среднее": by_hour.values / NUM_DAYS})
        fig_hour = go.Figure(go.Bar(
            x=by_hour["Час"], y=by_hour["Среднее"], text=[money(v) for v in by_hour["Среднее"]],
            textposition="outside", marker_color="#FF9800",
            hovertemplate="%{x}:00 — %{y:,.0f} ₽<extra></extra>",
        ))
        fig_hour.update_layout(xaxis_title="Час", yaxis_title="Сумма",
                               yaxis_tickformat=",.0f", hovermode="x unified")
        chart_layout(fig_hour, "Средняя выручка по часам", height=340)
        st.plotly_chart(fig_hour, use_container_width=True)


def page_sources() -> None:
    st.header("Источники")
    if D_SRC not in o_sales.columns:
        st.info(f"В таблице нет колонки «{D_SRC}».")
        return

    by = (o_sales.groupby(D_SRC)
          .agg(Заказы=(D_OID, "nunique"), Выручка=(D_TOTAL, "sum"))
          .reset_index())
    by["Средний чек"] = (by["Выручка"] /
                         by["Заказы"].astype(float).replace(0.0, float("nan")))
    by["Доля"] = by["Выручка"] / by["Выручка"].sum() if by["Выручка"].sum() else 0
    by = by.sort_values("Выручка", ascending=False)

    c1, c2, c3 = st.columns(3)
    c1.metric("Выручка", money(float(by["Выручка"].sum())))
    c2.metric("Заказов", f"{int(by['Заказы'].sum()):,}".replace(",", " "))
    c3.metric("Источников", f"{len(by)}")

    cl, cr = st.columns(2)
    with cl:
        fig = px.bar(
            by, x=D_SRC, y="Выручка", text=[money(v) for v in by["Выручка"]],
            title="Выручка по источникам", color=D_SRC,
        )
        fig.update_traces(textposition="outside", cliponaxis=False, marker_line_width=0)
        fig.update_layout(yaxis_tickformat=",.0f", bargap=0.4)
        chart_layout(fig, "Выручка по источникам", height=340)
        st.plotly_chart(fig, use_container_width=True)
    with cr:
        pie = px.pie(by, values="Выручка", names=D_SRC, hole=0.45)
        pie.update_traces(hovertemplate="%{label}: %{value:,.0f} ₽ (%{percent})<extra></extra>",
                          textinfo="label+percent", textposition="inside",
                          marker_line_color="white", marker_line_width=2)
        chart_layout(pie, "Доли источников", height=340)
        st.plotly_chart(pie, use_container_width=True)

    fig2 = px.bar(
        by, x=D_SRC, y="Заказы", text="Заказы",
        title="Количество заказов по источникам", color=D_SRC,
    )
    fig2.update_traces(textposition="outside", cliponaxis=False, marker_line_width=0)
    fig2.update_layout(bargap=0.4)
    chart_layout(fig2, "Количество заказов по источникам", height=320)
    st.plotly_chart(fig2, use_container_width=True)

    st.markdown("#### Подробно")
    rows = []
    for _, r in by.iterrows():
        rows.append(([str(r[D_SRC]), int_str(r["Заказы"]), money_str(r["Выручка"]),
                      money_str(r["Средний чек"]), f"{r['Доля']:.0%}"], False))
    total_cnt = float(by["Заказы"].sum())
    rows.append((["ИТОГО", int_str(total_cnt),
                  money_str(by["Выручка"].sum()),
                  money_str(by["Выручка"].sum() / total_cnt if total_cnt else 0.0),
                  "100%"], True))
    st.markdown(html_table([D_SRC, "Заказов", "Выручка, ₽", "Средний чек, ₽", "Доля"], rows),
                unsafe_allow_html=True)


def page_assortment() -> None:
    st.header("Ассортимент")
    gc = google_client()
    sh = gc.open_by_key(CFG["spreadsheet_id"])
    if I_INFO.get("dates_note"):
        st.info(I_INFO["dates_note"])
    if not ITEMS_HAVE_DATE:
        st.warning(
            f"В листе позиций нет колонки «{D_DATE}», а связать позиции с заказами "
            f"по «{D_OID}» не удалось — период применить нельзя, показаны все данные. "
            "Поэтому суммы за месяц и за всё время смешаны."
        )

    # годится ли колонка «Сумма позиции» — проверяем ниже, по итогам за период
    chk = u.items_check(orders, items, COLS)

    df = i_period.copy()
    before = len(df)
    dropped = 0
    collapse = st.checkbox("Схлопнуть строки «заказ + блюдо»", value=False,
                           help="Включайте, только если уверены, что в заказе не может быть "
                                "двух строк одного блюда. Иначе потеряете реальные порции.")
    st.caption("Это нужно редко: галочка склеивает повторяющиеся строки одного блюда "
               "внутри заказа. Если гость может взять две порции одного блюда — "
               "не включайте, иначе вторая пропадёт из отчёта.")
    if collapse:
        df = df.drop_duplicates(subset=[D_OID, D_DISH], keep="first")
        dropped = before - len(df)

    by = (df.groupby(D_DISH)
          .agg(**{"Кол-во": (D_QTY, "sum"), "Выручка": (D_ISUM, "sum")})
          .reset_index())
    by["Среднее кол-во в день"] = by["Кол-во"] / NUM_DAYS
    by["Средняя выручка в день"] = by["Выручка"] / NUM_DAYS
    by = by.sort_values("Средняя выручка в день", ascending=False)

    total = pd.DataFrame([{D_DISH: "ИТОГО", "Кол-во": "—", "Выручка": by["Выручка"].sum(),
                           "Среднее кол-во в день": "—",
                           "Средняя выручка в день": by["Средняя выручка в день"].sum()}])
    shown = pd.concat([total, by], ignore_index=True)

    # Главный критерий — итоги за ОДИН и тот же период. Он не зависит от того,
    # с какой стороны сравнивать, и виден в двух цифрах на экране.
    period_items = float(by["Выручка"].sum())
    period_orders = float(o_sales[D_TOTAL].sum())
    ratio = period_items / period_orders if period_orders else 0.0
    inflated = period_orders > 0 and ratio > 1.3
    thinned = period_orders > 0 and ratio < 0.7
    bad = inflated or thinned

    c1, c2, c3 = st.columns(3)
    c1.metric("Блюд в таблице", f"{len(by)}")
    c2.metric("Сумма позиций", "не считается" if bad else money(period_items))
    c3.metric("Выручка по заказам", money(period_orders))

    # --- Выручка по группам (категории из листа «Прайс») ---
    def _dish_groups() -> dict:
        gmap = {}
        try:
            pr = _read_sheet(sh, "Прайс")
            cur = ""
            for _, r in pr.iterrows():
                nm = str(r.iloc[0]).strip() if len(pr.columns) > 0 else ""
                old = str(r.iloc[1]).strip() if len(pr.columns) > 1 else ""
                unit = str(r.iloc[2]).strip() if len(pr.columns) > 2 else ""
                price = str(r.iloc[6]).strip() if len(pr.columns) > 6 else ""
                if nm and not unit and not price:
                    cur = nm
                elif nm:
                    gmap[nm.lower()] = cur
                    if old:
                        gmap[old.lower()] = cur
        except Exception:
            pass
        try:
            sop = _read_sheet(sh, "Сопоставление названий")
            for _, r in sop.iterrows():
                canon = str(r.iloc[0]).strip().lower() if len(sop.columns) > 0 else ""
                g = gmap.get(canon)
                if not g:
                    continue
                for ci in (0, 2, 6, 8):
                    if len(sop.columns) > ci and r.iloc[ci]:
                        gmap.setdefault(str(r.iloc[ci]).strip().lower(), g)
        except Exception:
            pass
        return gmap

    gmap = _dish_groups()

    def dish_group(dish) -> str:
        d = str(dish).strip().lower()
        if d in gmap:
            return gmap[d]
        if 'доставк' in d or d == 'услуга': return 'Доставка'
        if 'пицца' in d: return 'Пицца'
        if 'люля' in d: return 'Люля-кебаб'
        if 'пирог' in d or 'осет' in d: return 'Пирог'
        if 'баранин' in d or 'баран' in d or 'ягнен' in d: return 'Шашлык из баранины'
        if 'говядин' in d or 'говяд' in d: return 'Шашлык из говядины'
        if 'куриц' in d or 'курин' in d or 'филе' in d or 'грудк' in d or 'крылыш' in d or 'бёдр' in d or 'бедр' in d: return 'Шашлык из курицы (порционно)'
        if 'свин' in d or 'ребр' in d or 'корейк' in d or 'вырезк' in d or 'колбас' in d or 'шея' in d or 'карбонат' in d or 'сало' in d: return 'Шашлык из свинины (порционно)'
        if 'сет' in d: return 'Сеты'
        if 'картоф' in d or 'картош' in d or 'гарнир' in d or 'овощ' in d or 'рис' in d or 'пюр' in d or 'дольк' in d: return 'Гарниры'
        if 'соус' in d or 'лук' in d or 'кетчуп' in d or 'майонез' in d: return 'Соусы'
        if 'хлеб' in d or 'лаваш' in d or 'лепеш' in d or 'матнакаш' in d or 'чиабат' in d: return 'Хлеб'
        if 'рыба' in d or 'форель' in d or 'семга' in d or 'семг' in d or 'осетр' in d or 'осётр' in d or 'судак' in d or 'скумбри' in d: return 'Рыба'
        if 'марин' in d: return 'Маринад'
        if 'морс' in d or 'лимонад' in d or 'напиток' in d or 'сок' in d or 'чай' in d or 'кофе' in d or 'вода' in d or 'коктейл' in d: return 'Готовые блюда'
        return 'Прочее'

    gdf = df.copy()
    gdf["_g"] = gdf[D_DISH].map(dish_group)
    grp = (gdf.groupby("_g")[D_ISUM].sum().reset_index()
           .rename(columns={"_g": "Группа", D_ISUM: "Выручка"}))
    grp = grp.sort_values("Выручка", ascending=False)
    total_g = grp["Выручка"].sum() or 1.0
    grp["Доля"] = grp["Выручка"] / total_g

    st.markdown("#### Выручка по группам")
    st.caption("Группы — как в листе «Прайс». Учитывается текущий период из сайдбара.")

    pie_g = px.pie(grp, values="Выручка", names="Группа", hole=0.35)
    pie_g.update_traces(
        textinfo="label+percent",
        textposition="inside",
        insidetextorientation="horizontal",
        hovertemplate="%{label}<br>%{value:,.0f} ₽ (%{percent:.1%})<extra></extra>",
    )
    pie_g.update_layout(
        title=dict(text="Выручка по группам", x=0, xanchor="left",
                   font=dict(size=15, color="#1F2937")),
        height=560,
        margin=dict(t=64, b=24, l=8, r=8),
        showlegend=False,
    )
    st.plotly_chart(pie_g, use_container_width=True)

    tbl = grp[["Группа", "Выручка", "Доля"]].copy()
    tbl["Выручка"] = tbl["Выручка"].apply(money_str)
    tbl["Доля"] = tbl["Доля"].apply(lambda v: f"{v:.1%}")
    st.dataframe(tbl.rename(columns={"Выручка": "Выручка, ₽"}), use_container_width=True, hide_index=True)

    # Продано мяса (сырьё), кг
    try:
        meat = _read_sheet(sh, "Мясо продано")
    except gspread.WorksheetNotFound:
        meat = pd.DataFrame()

    def _mn(v):
        try:
            return float(str(v).replace("\u00a0", " ").replace(" ", "").replace(",", "."))
        except Exception:
            return 0.0

    def _meat_kind(name):
        d = str(name).lower()
        # не мясо: приправы, соусы, оболочки
        if any(k in d for k in ("приправа", "специ", "соус", "оболочк")):
            return None
        if any(k in d for k in ("говяд", "пашина", "телят")):
            return "Говядина"
        if any(k in d for k in ("баран", "ягнен", "каре", "голяшк")):
            return "Баранина"
        if any(k in d for k in ("свин", "шея", "сало", "бекон", "карбонад", "грудинк")):
            return "Свинина"
        if any(k in d for k in ("куриц", "курин", "бедро", "бедр", "голень", "крыл", "филе", "грудк", "окорок", "тушка")):
            return "Курица"
        return None

    if not meat.empty and len(meat.columns) > 2:
        meat.columns = [str(c).strip() for c in meat.columns]
        mdf = meat.copy()

        def _parse_col(c):
            if c not in mdf.columns:
                return pd.Series([0.0] * len(mdf))
            return pd.to_numeric(
                mdf[c].astype(str).str.replace("\u00a0", " ").str.replace(" ", "")
                .str.replace(",", "."), errors="coerce",
            ).fillna(0.0)

        mdf["Сырьё (без ужарки), кг"] = _parse_col("Сырьё (без ужарки), кг")
        mdf["Готовое (с ужаркой), кг"] = _parse_col("Готовое (с ужаркой), кг")
        if mdf["Сырьё (без ужарки), кг"].sum() == 0 and "Кг" in mdf.columns:
            mdf["Сырьё (без ужарки), кг"] = _parse_col("Кг")
        if mdf["Готовое (с ужаркой), кг"].sum() == 0 and "Без ужарки, кг" in mdf.columns:
            mdf["Готовое (с ужаркой), кг"] = _parse_col("Без ужарки, кг")
        d1s = st.session_state.get("d1")
        d2s = st.session_state.get("d2")
        mo1 = d1s.strftime("%Y-%m") if d1s is not None else None
        mo2 = d2s.strftime("%Y-%m") if d2s is not None else None
        if mo1 and mo2:
            mdf = mdf[(mdf["Месяц"] >= mo1) & (mdf["Месяц"] <= mo2)]
        if not mdf.empty:
            # куплено (приход) за тот же период
            bought = {}
            try:
                pr = _read_sheet(sh, "Приход")
            except gspread.WorksheetNotFound:
                pr = pd.DataFrame()
            if not pr.empty and len(pr.columns) > 4:
                for _, rr in pr.iterrows():
                    dt = str(rr.iloc[0]).strip()[:10]
                    if len(dt) < 7:
                        continue
                    mo = dt[:7]
                    if mo1 and mo2 and not (mo1 <= mo <= mo2):
                        continue
                    kind = _meat_kind(rr.iloc[3])
                    if kind:
                        bought[kind] = bought.get(kind, 0.0) + _mn(rr.iloc[4])

            st.markdown("#### Продано мяса: без ужарки (сырьё) и с ужаркой (готовое), кг")
            st.caption("Продано (без ужарки) — сколько сырья ушло до готовки (готовый вес × коэффициент ужарки: "
                       "шашлык 1.4, люля 1.0, курица с костью 1.5). Продано (с ужаркой) — вес в тарелке. "
                       "Куплено — из листа «Приход» за выбранный период.")
            agg = (mdf.groupby("Мясо")[["Сырьё (без ужарки), кг", "Готовое (с ужаркой), кг"]].sum().reset_index()
                   .rename(columns={"Сырьё (без ужарки), кг": "Продано (без ужарки), кг",
                                    "Готовое (с ужаркой), кг": "Продано (готовое, с ужаркой), кг"})
                   .sort_values("Продано (без ужарки), кг", ascending=False))
            agg["Куплено, кг"] = agg["Мясо"].map(lambda m: round(bought.get(m, 0.0), 1))
            agg["Остаток на конец, кг"] = [
                round(b - s, 1) if b > 0 else None
                for b, s in zip(agg["Куплено, кг"], agg["Продано (без ужарки), кг"])
            ]
            bar_m = px.bar(agg, x="Мясо", y="Продано (без ужарки), кг", color="Мясо")
            bar_m.update_traces(showlegend=False)
            chart_layout(bar_m, "Продано мяса (без ужарки, сырьё), кг", height=360)
            st.plotly_chart(bar_m, use_container_width=True)
            st.dataframe(
                agg[["Мясо", "Продано (без ужарки), кг", "Продано (готовое, с ужаркой), кг",
                     "Куплено, кг", "Остаток на конец, кг"]],
                use_container_width=True, hide_index=True,
            )
            st.caption("Остаток на конец = Куплено − Продано (сырьё). "
                       "Пусто, если по мясу не было прихода за период.")

    if bad:
        if inflated:
            rows_duplicated = (chk.get("ok") and 0.9 <= chk["median"] <= 1.1
                               and chk["share_ok"] < 0.8)
            if rows_duplicated:
                st.error(
                    f"**Строки позиций в таблице задвоены.**\n\n"
                    f"У большинства заказов сумма позиций совпадает с суммой заказа "
                    f"(типичное отношение {chk['median']:.2f}), но если сложить все позиции, "
                    f"получается в {ratio:.1f} раза больше выручки "
                    f"({money(period_items)} против {money(period_orders)}). Значит у части "
                    "заказов одни и те же строки записаны несколько раз.\n\n"
                    "Абсолютные рубли по блюдам поэтому не считаю — ниже показаны **доли**, "
                    "пересчитанные от сумм заказов."
                )
            else:
                st.error(
                    f"**Колонка «{D_ISUM}» заполнена неверно.** Сумма позиций в {ratio:.1f} раза "
                    f"больше выручки ({money(period_items)} против {money(period_orders)}). "
                    "В норме это одно и то же число. Значит в колонку пишется не сумма позиции — "
                    "например, сумма всего заказа в каждой строке. Пока это не исправлено в выгрузке, "
                    "**выручка по блюдам не считается**, ниже показано только количество."
                )
        else:
            st.error(
                f"**В листе позиций не хватает данных.** Сумма позиций составляет всего "
                f"{ratio:.0%} от выручки ({money(period_items)} против {money(period_orders)}). "
                "Либо в позициях нет части заказов, либо к ним не применился период. "
                "Выручка по блюдам не считается."
            )
        st.markdown("**Первые 3 строки листа позиций — покажите разработчику выгрузки**")
        st.code(" | ".join(str(c) for c in items_raw.columns))
        st.dataframe(items_raw.head(3), use_container_width=True)
        if chk.get("ok"):
            st.caption(
                f"Проверка по заказам: типичное отношение «позиции / заказ» = "
                f"{chk['median']:.2f}, совпало у {chk['share_ok']:.0%} "
                f"(сверено заказов: {chk['orders']}). Если медиана ≈ 1.0, а сумма "
                "раздута — значит у части заказов строки позиций записаны несколько раз."
            )
        else:
            st.caption(f"Проверка по заказам не удалась: {chk.get('reason')}")
        if dropped:
            st.caption(f"Схлопнуто строк: {dropped}")

        # Абсолютным суммам верить нельзя, а долям — можно: сумма каждого заказа
        # известна из листа заказов, распределяем её по блюдам.
        mix = u.dish_mix(i_period, orders, COLS)
        if len(mix):
            st.markdown("#### Доли по выручке (пересчитаны от сумм заказов)")
            st.caption("Сумма каждого заказа взята из листа заказов и распределена по его "
                       "блюдам пропорционально. Абсолютные рубли не показываю — они завышены. "
                       "Количество не складываю: у разных блюд разные единицы.")
            bar2 = px.bar(mix.head(15), x="Доля выручки", y=D_DISH, orientation="h")
            bar2.update_traces(cliponaxis=False, marker_line_width=0)
            chart_layout(bar2, "Топ-15 по доле выручки", height=460)
            st.plotly_chart(bar2, use_container_width=True)
            mix_view = mix.rename(columns={"Выручка": "Выручка, ₽"})
            mix_view["Выручка, ₽"] = [money_str(v) for v in mix_view["Выручка, ₽"]]
            st.dataframe(
                mix_view.set_index(D_DISH).style.format(
                    {"Доля выручки": "{:.1%}", "Доля кол-ва": "{:.1%}"}),
                use_container_width=True,
            )
        return

    if dropped:
        st.caption(f"Схлопнуто строк: {dropped}")
    if 0.85 < ratio <= 1.3 or 0.7 <= ratio < 0.85:
        st.warning(f"Сумма позиций относится к выручке как {ratio:.2f} — близко, но не 1.0. "
                   "Проверьте «Диагностику».")

    bar = px.bar(by.head(15), x="Средняя выручка в день", y=D_DISH, orientation="h")
    bar.update_traces(cliponaxis=False, marker_line_width=0)
    chart_layout(bar, "Топ-15 по выручке в день", height=460)
    st.plotly_chart(bar, use_container_width=True)
    st.caption("Сравнение только по выручке. Количество не складываю: в СБИС у разных блюд "
               "разные единицы — мясо в граммах, гарниры в килограммах, штучное в штуках. "
               "Колонка «Кол-во (как в СБИС)» показана для справки. Средние «в день» "
               "остались на графике, чтобы таблица была узкой.")

    # Единица измерения появится, как только её добавят в выгрузку.
    unit_col = next((c for c in items.columns
                     if str(c).strip().lower() in ("ед", "ед.", "единица", "ед.изм",
                                                   "единица измерения", "unit")), None)
    units = items.groupby(D_DISH)[unit_col].first().to_dict() if unit_col else {}

    total_rev = float(by["Выручка"].sum()) or 1.0
    rows = []
    for _, r in by.iterrows():
        share = float(r["Выручка"]) / total_rev
        rows.append(([str(r[D_DISH]), str(units.get(r[D_DISH], "—")),
                      int_str(r["Кол-во"]), money_str(r["Выручка"]),
                      f"{share:.0%}"], False))
    rows.append((["ИТОГО", "—", "—", money_str(by["Выручка"].sum()), "100%"], True))

    st.markdown(
        html_table([D_DISH, "Ед. изм.", "Кол-во", "Выручка, ₽", "Доля выручки"], rows),
        unsafe_allow_html=True,
    )


def page_diagnostics() -> None:
    st.header("Диагностика")
    st.caption("Здесь видно, куда уходят строки и рубли. Если цифры не сходятся — "
               "сначала сюда, потом в код.")

    with st.expander("Конфиг и колонки", expanded=bool(COL_NOTES)):
        st.code(f"config: {CFG_PATH}")
        st.code(f"таблица: {CFG['spreadsheet_id']}")
        st.code(f"ключ: {CFG['credentials_file']}")
        st.code(f"листы: заказы = {CFG['sheets'].get('orders')}, позиции = {CFG['sheets'].get('items')}")
        mapping = pd.DataFrame([
            {"Роль": key,
             "Колонка в таблице": COLS[key],
             "В конфиге было": CFG.get("found_as", {}).get(f"columns.{key}") or "—"}
            for key in COLS
        ])
        st.dataframe(mapping, use_container_width=True)
        for note in COL_NOTES:
            if "НЕ найдена" in note:
                st.error(note)
            else:
                st.info(note)

    rec = u.reconcile(orders, o_period, i_period, COLS, d1, d2)
    st.markdown("#### Сверка за период")
    st.dataframe(rec.style.format({"Сумма ₽": "{:,.2f}"}, na_rep=""), use_container_width=True)

    st.markdown("#### Что было отброшено при загрузке")
    cols = st.columns(4)
    cols[0].metric("Строк заказов", f"{O_INFO['rows_raw']} → {O_INFO['rows_after']}")
    cols[1].metric("Полных дублей заказов", f"{O_INFO.get('full_dup_rows', 0)}",
                   f"−{money(O_INFO.get('full_dup_sum', 0))}", delta_color="inverse")
    cols[2].metric("Дат не распознано", f"{O_INFO.get('bad_date_rows', 0)}",
                   f"{money(O_INFO.get('bad_date_sum', 0))}", delta_color="inverse")
    cols[3].metric("Строк с «плохой» суммой", f"{O_INFO.get('bad_money_rows', 0)}",
                   delta_color="inverse")

    cols = st.columns(4)
    cols[0].metric("Строк позиций", f"{I_INFO['rows_raw']} → {I_INFO['rows_after']}")
    cols[1].metric("Полных дублей позиций", f"{I_INFO.get('full_dup_rows', 0)}",
                   f"−{money(I_INFO.get('full_dup_sum', 0))}", delta_color="inverse")
    cols[2].metric("Сумма позиций после чистки", money(I_INFO.get("items_total", 0)))
    cols[3].metric("Сумма заказов после чистки", money(O_INFO.get("revenue_total", 0)))

    if O_INFO.get("order_id_dropped_sum", 0) > 0:
        st.error(
            f"**Найдена вероятная причина недостачи.** {O_INFO['order_id_conflict_rows']} строк "
            f"имеют повторяющийся номер заказа, в них {money(O_INFO['order_id_conflict_sum'])}. "
            f"Старый код `drop_duplicates(subset=[order_id], keep='first')` удалял лишние "
            f"и терял **{money(O_INFO['order_id_dropped_sum'])}**. Сейчас они сохранены."
        )

    st.markdown("#### Сходится ли «Сумма позиции» с суммой заказа")
    chk = u.items_check(orders, items, COLS)
    if not chk.get("ok"):
        st.info(f"Проверить нельзя: {chk.get('reason')}")
    else:
        c1, c2 = st.columns(2)
        c1.metric("Заказов сверено", f"{chk['orders']}")
        c2.metric("Позиции совпали с заказом", f"{chk['share_ok']:.0%}")
        st.caption(f"Типичное отношение «сумма позиций / сумма заказа» = {chk['median']:.2f}")
        if 0.95 <= chk["median"] <= 1.05 and chk["share_ok"] > 0.8:
            st.success("Колонки в порядке: сумма позиций каждого заказа равна сумме заказа.")
        else:
            st.error(
                f"Сумма позиций не равна сумме заказа: типичное отношение {chk['median']:.2f}. "
                "Значит в колонку «" + COLS["item_sum"] + "» пишется не то, что нужно "
                "(например, сумма всего заказа в каждой строке). Это ошибка выгрузки, "
                "а не дашборда — раздел «Ассортимент» будет завышен."
            )
        with st.expander("Худшие 5 заказов"):
            st.dataframe(chk["worst"].style.format("{:,.2f}"), use_container_width=True)

    st.markdown("#### Правила дедупликации позиций (на сыром листе)")
    st.caption("Сравните столбец «Сумма после» с выручкой по заказам за тот же период. "
               "Если какое-то правило даёт ≈ выручку — выгрузка задвоена, и лечится "
               "именно таким ключом.")
    try:
        st.dataframe(u.dedupe_scenarios_raw(items_raw, COLS)
                     .style.format({"Сумма после": "{:,.2f}"}),
                     use_container_width=True)
    except Exception as exc:                              # noqa: BLE001
        st.warning(f"Не удалось построить правила дедупликации: {exc}")

    st.markdown("#### По месяцам")
    st.dataframe(u.monthly(orders, COLS).style.format("{:,.0f}", na_rep="—"),
                 use_container_width=True)

    for title, table in (O_INFO.get("tables") or {}).items():
        with st.expander(title, expanded=title.startswith("Повторяющиеся")):
            st.dataframe(table, use_container_width=True)
    for title, table in (I_INFO.get("tables") or {}).items():
        with st.expander(title):
            st.dataframe(table, use_container_width=True)


def page_foodcost() -> None:
    st.header("Фудкост")
    st.info("Модуль в разработке. Нужны закупочные цены по ингредиентам и техкарты блюд.")


def page_kz() -> None:
    st.header("Кредиторская задолженность")

    import gspread
    import re

    def _money(v):
        if v in (None, ""):
            return 0.0
        s = str(v).replace("\u00a0", " ").replace(" ", "").replace("₽", "").replace("р.", "")
        neg = s.startswith("-") or "(" in str(v)
        s = re.sub(r"[^\d.\-]", "", s.replace(",", "."))
        if not re.search(r"\d", s):
            return 0.0
        parts = s.split(".")
        if len(parts) > 2:
            s = "".join(parts[:-1]) + "." + parts[-1]
        try:
            val = float(s)
        except ValueError:
            return 0.0
        return -val if neg else val

    gc = google_client()
    sh = gc.open_by_key(CFG["spreadsheet_id"])

    # сводка по контрагентам
    try:
        summ = _read_sheet(sh, "Кредиторская задолженность")
    except gspread.WorksheetNotFound:
        st.info("Лист «Кредиторская задолженность» не найден. Данные пока не загружены.")
        return

    debts = []
    for _, r in summ.iterrows():
        name = str(r.iloc[0]).strip()
        if not name or name.lower() == "итого":
            continue
        debts.append((name, _money(r.iloc[3])))

    if not debts:
        st.info("В листе «Кредиторская задолженность» нет данных.")
        return

    cols = st.columns(len(debts))
    total = 0.0
    for i, (name, debt) in enumerate(debts):
        total += debt
        cols[i].metric(name, money(debt))
    st.metric("Итого задолженность", money(total))

    # неоплаченные поставки
    try:
        supply = _read_sheet(sh, "Поставки Продмаркет")
    except gspread.WorksheetNotFound:
        st.info("Лист «Поставки Продмаркет» не найден.")
        return

    st.markdown("---")
    st.markdown("### Поставки Продмаркета (неоплаченные)")
    if supply.empty:
        st.write("Неоплаченных поставок нет.")
        return

    view = supply.copy()
    view.columns = [str(c).strip() for c in view.columns]
    for c in view.columns[1:]:
        view[c] = [money(_money(v)) for v in view[c]]
    st.dataframe(view, use_container_width=True, hide_index=True)
    st.caption("«Сумма поставки» — полная сумма, «Остаток» — сколько ещё должны. "
               "Частично оплаченные поставки видны по разнице.")


def page_staff() -> None:
    st.header("Персонал")

    import gspread
    import re
    from collections import Counter

    def _money(v):
        if v in (None, ""):
            return 0.0
        s = str(v).replace("\u00a0", " ").replace(" ", "").replace("₽", "").replace("р.", "")
        neg = s.startswith("-") or "(" in str(v)
        s = re.sub(r"[^\d.\-]", "", s.replace(",", "."))
        if not re.search(r"\d", s):
            return 0.0
        parts = s.split(".")
        if len(parts) > 2:
            s = "".join(parts[:-1]) + "." + parts[-1]
        try:
            val = float(s)
        except ValueError:
            return 0.0
        return -val if neg else val

    gc = google_client()
    sh = gc.open_by_key(CFG["spreadsheet_id"])

    try:
        emp = _read_sheet(sh, "Сотрудники")
    except gspread.WorksheetNotFound:
        st.info("Лист «Сотрудники» не найден. Заполни: Сотрудник | Направление | Стоимость смены.")
        return

    try:
        tab = _read_sheet(sh, "Табель")
    except gspread.WorksheetNotFound:
        st.info("Лист «Табель» не найден. Заполни его через форму табеля.")
        return

    rate = {}
    direction = {}
    for _, r in emp.iterrows():
        name = str(r.iloc[0]).strip()
        if not name:
            continue
        rate[name] = _money(r.iloc[2])
        direction[name] = str(r.iloc[1]).strip() if len(emp.columns) > 1 else ""

    # период из общего выбора в сайдбаре
    d1 = st.session_state.get("d1")
    d2 = st.session_state.get("d2")

    def _in_period(dt):
        if d1 is None or d2 is None:
            return True
        try:
            s = str(dt).strip()[:10]
            dd = datetime.strptime(s, "%Y-%m-%d").date() if "-" in s else datetime.strptime(s, "%d.%m.%Y").date()
            return d1 <= dd <= d2
        except Exception:
            return True

    # долг нарастающим итогом: считаем с ноября до конца выбранного периода
    CUM_START = date(2026, 11, 1)

    def _cum_dt(dt):
        try:
            s = str(dt).strip()[:10]
            dd = datetime.strptime(s, "%Y-%m-%d").date() if "-" in s else datetime.strptime(s, "%d.%m.%Y").date()
            if dd < CUM_START:
                return False
            if d2 is not None and dd > d2:
                return False
            return True
        except Exception:
            return True

    shifts = Counter()
    dir_shifts = Counter()
    for _, r in tab.iterrows():
        dt = str(r.iloc[0]).strip() if len(tab.columns) > 0 else ""
        name = str(r.iloc[1]).strip() if len(tab.columns) > 1 else ""
        code = str(r.iloc[2]).strip().upper() if len(tab.columns) > 2 else ""
        d = str(r.iloc[3]).strip() if len(tab.columns) > 3 else ""
        if not _in_period(dt):
            continue
        if code in ("Р", "P"):
            shifts[name] += 1
            dd = d or direction.get(name, "")
            dir_shifts[dd or "не указано"] += 1

    st.markdown("### ФОТ и смены")
    if not shifts:
        st.info("В табеле пока нет рабочих смен (код «Р»). Заполни через форму табеля.")
        return

    # начислено (из листа «Начислено» — твоя колонка «фот начислено»)
    nach = {}
    cum_nach = {}
    try:
        nac = _read_sheet(sh, "Начислено")
        if not nac.empty and len(nac.columns) > 2:
            for _, r in nac.iterrows():
                ndt = str(r.iloc[1]).strip() if len(nac.columns) > 1 else ""
                nm = str(r.iloc[0]).strip()
                val = _money(r.iloc[2])
                if _in_period(ndt):
                    nach[nm] = nach.get(nm, 0.0) + val
                if _cum_dt(ndt):
                    cum_nach[nm] = cum_nach.get(nm, 0.0) + val
    except gspread.WorksheetNotFound:
        nach = {}

    # выплачено (полная зарплата за месяц) из листа «Выплаты»
    paid = {}
    cum_paid = {}
    try:
        pay = _read_sheet(sh, "Выплаты")
        if not pay.empty and len(pay.columns) > 2:
            for _, r in pay.iterrows():
                pdt = str(r.iloc[1]).strip() if len(pay.columns) > 1 else ""
                nm = str(r.iloc[0]).strip()
                val = _money(r.iloc[2])
                if _in_period(pdt):
                    paid[nm] = paid.get(nm, 0.0) + val
                if _cum_dt(pdt):
                    cum_paid[nm] = cum_paid.get(nm, 0.0) + val
    except gspread.WorksheetNotFound:
        paid = {}

    # должность (кто есть кто)
    dolzhnost = {
        "Арман": "администратор", "Карине": "администратор",
        "Олеся": "доставка", "Женя": "доставка", "ЛЕХА": "доставка", "Леха": "доставка",
        "Серг": "повар / мясо", "Сергей": "повар / мясо",
        "Оганес": "повар / мясо", "Стас": "повар / мясо",
        "Рома": "повар / мясо", "Роман": "повар / мясо",
        "ЛУС": "повар / тесто", "Лусине": "повар / тесто",
        "Арус": "повар / тесто",
        "Мок": "уборщица", "МОК": "уборщица",
    }

    # все сотрудники: у кого есть смены, начислено или выплачено
    all_names = set(shifts) | set(nach) | set(paid) | set(cum_nach) | set(cum_paid)
    rows = []
    for name in sorted(all_names, key=lambda x: -cum_nach.get(x, 0.0)):
        r = rate.get(name, 0.0)
        n = shifts.get(name, 0)
        fot = round(nach.get(name, 0.0), 2)          # начислено за период
        p = round(paid.get(name, 0.0), 2)            # выплачено за период
        # баланс в знаке «− долг / + переплата» = выплачено − начислено
        cn_before = cum_nach.get(name, 0.0) - fot    # начислено до периода
        cp_before = cum_paid.get(name, 0.0) - p      # выплачено до периода
        debt_start = round(cp_before - cn_before, 2)  # долг на начало периода
        debt_end = round(cum_paid.get(name, 0.0) - cum_nach.get(name, 0.0), 2)  # долг на конец
        rows.append([name, dolzhnost.get(name, ""), direction.get(name, ""),
                     n, r, debt_start, fot, p, debt_end])

    df = pd.DataFrame(rows, columns=["Сотрудник", "Должность", "Направление", "Смены", "Ставка, ₽",
                                     "Долг на начало, ₽", "Начислено, ₽", "Выплачено, ₽",
                                     "Долг, ₽ (− долг / + переплата)"])

    def _red_neg(v):
        try:
            return "color:#c62828;font-weight:600" if float(v) < 0 else ""
        except Exception:
            return ""

    def _fmt(v):
        try:
            return f"{int(round(float(v))):,}".replace(",", " ")
        except Exception:
            return v

    num_cols = ["Смены", "Ставка, ₽", "Долг на начало, ₽", "Начислено, ₽", "Выплачено, ₽",
                "Долг, ₽ (− долг / + переплата)"]
    styled = df.style.map(_red_neg, subset=["Долг на начало, ₽", "Долг, ₽ (− долг / + переплата)"])
    styled = styled.format(_fmt, subset=num_cols)
    st.dataframe(styled, use_container_width=True, hide_index=True)

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Долг на начало", money(df["Долг на начало, ₽"].sum()))
    c2.metric("Начислено (ФОТ)", money(df["Начислено, ₽"].sum()))
    c3.metric("Выплачено", money(df["Выплачено, ₽"].sum()))
    c4.metric("Долг (− / +)", money(df["Долг, ₽ (− долг / + переплата)"].sum()))

    if dir_shifts:
        st.markdown("### Смены по направлениям")
        dd = pd.DataFrame([[k, v] for k, v in dir_shifts.items()], columns=["Направление", "Смены"])
        st.dataframe(dd, use_container_width=True, hide_index=True)

    # производительность: выручка по направлению ÷ смены
    def dish_direction(dish):
        d = str(dish).lower()
        if any(k in d for k in ("пицц", "пирог", "хлеб", "лаваш", "лепеш", "тесто", "матнакаш", "осет", "шаурм")):
            return "Тесто"
        if any(k in d for k in ("люля", "шашлык", "стейк", "ребра", "корейка", "шея", "баранин",
                                "голень", "крылыш", "филе", "бёдра", "куриц", "колбас", "форель",
                                "семга", "осётр", "перепёл", "мангал", "гриль", "вырезк", "печень",
                                "картошка дольк", "сет")):
            return "Мясо"
        return "Прочее"

    try:
        pos = _read_sheet(sh, "Позиции")
    except gspread.WorksheetNotFound:
        pos = pd.DataFrame()

    rev = Counter()
    if not pos.empty and len(pos.columns) > 5:
        for _, r in pos.iterrows():
            dt = str(r.iloc[2]).strip() if len(pos.columns) > 2 else ""
            if not _in_period(dt):
                continue
            rev[dish_direction(r.iloc[3])] += _money(r.iloc[5])

    if rev and dir_shifts:
        st.markdown("### Производительность (выручка ÷ смены)")
        pr = []
        for d in ("Мясо", "Тесто"):
            s = dir_shifts.get(d, 0)
            r = rev.get(d, 0)
            pr.append([d, s, round(r, 0), round(r / s, 0) if s else 0])
        pv = pd.DataFrame(pr, columns=["Направление", "Смены", "Выручка, ₽", "Выручка на смену, ₽"])
        st.dataframe(pv, use_container_width=True, hide_index=True)


PAGES = {
    "Основные показатели": page_overview,
    "Источники": page_sources,
    "Ассортимент": page_assortment,
    "Диагностика": page_diagnostics,
    "Фудкост": page_foodcost,
    "Кредиторская задолженность": page_kz,
    "Персонал": page_staff,
}
PAGES[page]()



