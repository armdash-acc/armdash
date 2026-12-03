"""
Чистые функции подготовки данных для дашборда "Армянский шашлык".

Здесь нет Streamlit и нет gspread — только pandas.
Благодаря этому один и тот же код используют:
  * app.py        — сам дашборд
  * diagnose.py   — консольный скрипт сверки, который показывает, куда делись деньги
  * selftest.py   — проверка логики на синтетических данных

Главный принцип: НИЧЕГО не выбрасываем молча.
Каждая отброшенная строка попадает в отчёт с суммой.
"""

from __future__ import annotations

import re

import pandas as pd

# --------------------------------------------------------------------------- #
#  ДЕНЬГИ
# --------------------------------------------------------------------------- #

_WS_RE = re.compile(r"[\s\u00a0\u202f\u2009]")
_CUR_RE = re.compile(r"(руб\.?|р\.|₽|rub|rur)", re.IGNORECASE)
_JUNK_RE = re.compile(r"[^0-9.\-]")


def _collapse_dots(x: str) -> str:
    """'1.234.567,89' -> '1234567.89'; '1.234' -> '1234' (три знака = разделитель тысяч)."""
    if not isinstance(x, str) or x.count(".") <= 1:
        return x
    head, _, tail = x.rpartition(".")
    if len(tail) in (1, 2):
        return head.replace(".", "") + "." + tail
    return x.replace(".", "")


def parse_money(series: pd.Series) -> pd.Series:
    """
    '3 686 302,41' / '3686302.41' / '1\u00a0234,5 ₽' / '(500)' -> float.
    Нераспознанное -> NaN (НЕ 0!). Ошибку разбора надо видеть, а не прятать.
    """
    s = series.astype("string").fillna("").str.strip()
    s = s.str.replace(_WS_RE, "", regex=True)
    s = s.str.replace(_CUR_RE, "", regex=True)
    neg = s.str.fullmatch(r"\(.*\)", na=False)
    s = s.str.replace(r"[()]", "", regex=True)
    s = s.str.replace(",", ".", regex=False)
    s = s.str.replace(_JUNK_RE, "", regex=True)
    s = s.map(_collapse_dots)
    out = pd.to_numeric(s, errors="coerce").astype("float64")
    return out.mask(neg, -out.abs())


# --------------------------------------------------------------------------- #
#  ДАТЫ
# --------------------------------------------------------------------------- #

_ISO_RE = r"^\d{4}[-./]\d{1,2}[-./]\d{1,2}"


def parse_dates(series: pd.Series, normalize: bool = True) -> pd.Series:
    """
    Понимает '01.10.2025', '2025-10-01', '01.10.2025 14:35', '46000' (дата Excel).
    Нераспознанное -> NaT.

    Важно: dayfirst=True применяется ТОЛЬКО к не-ISO строкам.
    Иначе pandas читает '2025-10-03' как 3 октября? нет — как 10 марта.
    """
    s = series.astype("string").fillna("").str.strip()
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")

    iso = s.str.match(_ISO_RE, na=False) & s.ne("")
    other = s.ne("") & ~iso

    if iso.any():
        out.loc[iso] = pd.to_datetime(s[iso], errors="coerce")
    if other.any():
        try:
            out.loc[other] = pd.to_datetime(
                s[other], errors="coerce", dayfirst=True, format="mixed"
            )
        except (TypeError, ValueError):          # старый pandas без format="mixed"
            out.loc[other] = pd.to_datetime(s[other], errors="coerce", dayfirst=True)

    # числовые серийники Excel (45000..80000 = 2023..2119)
    num = pd.to_numeric(s, errors="coerce")
    serial = out.isna() & num.between(20000, 80000)
    if serial.any():
        out.loc[serial] = pd.to_datetime(num[serial], unit="D", origin="1899-12-30")

    return out.dt.normalize() if normalize else out


# --------------------------------------------------------------------------- #
#  ИСТОЧНИКИ
# --------------------------------------------------------------------------- #

def normalize_source(value) -> str:
    x = str(value).strip().lower().replace("ё", "е")
    if x in {"", "nan", "none", "nat", "-"}:
        return "не указан"
    if "спис" in x or "writeoff" in x or "write-off" in x:
        return "списание"
    if "сайт" in x or "site" in x or "интернет" in x or "онлайн" in x:
        return "сайт"
    if "зал" in x or "hall" in x:
        return "зал"
    if "достав" in x or "delivery" in x:
        return "доставка"
    if "самовывоз" in x or "pickup" in x:
        return "самовывоз"
    if x in {"везде", "прочие", "прочее", "другой", "другое", "агрегатор"}:
        return "прочие"
    return str(value).strip()


def is_writeoff(source) -> bool:
    return normalize_source(source) == "списание"


# --------------------------------------------------------------------------- #
#  ПОДГОТОВКА ТАБЛИЦ
# --------------------------------------------------------------------------- #

def _clean_columns(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]
    return df


def _blank_mask(df: pd.DataFrame, cols: list[str]) -> pd.Series:
    m = pd.Series(True, index=df.index)
    for c in cols:
        if c in df.columns:
            m &= df[c].astype("string").fillna("").str.strip().eq("")
    return m


def prepare_orders(raw: pd.DataFrame, cols: dict) -> tuple[pd.DataFrame, dict]:
    """
    Возвращает (очищенные заказы, отчёт о проблемах).

    Ключевое отличие от старого кода: дубли удаляются только ПОЛНЫЕ
    (совпали все колонки). Если один order_id встречается в разных строках
    с разными суммами — это не дубль, это потерянные деньги, и они
    попадают в отчёт, а не в корзину.
    """
    df = _clean_columns(raw)
    date_col = cols["date"]
    total_col = cols["total"]
    oid_col = cols["order_id"]

    info: dict = {"rows_raw": len(df), "tables": {}}

    # --- даты ---------------------------------------------------------------
    raw_dates = df[date_col].astype("string").fillna("").copy() if date_col in df else pd.Series("", index=df.index, dtype="string")
    if date_col in df:
        df[date_col] = parse_dates(df[date_col])
    else:
        df[date_col] = pd.NaT

    bad_date = df[date_col].isna()
    if total_col in df.columns:
        df[total_col] = parse_money(df[total_col])
    else:
        df[total_col] = 0.0

    info["bad_date_rows"] = int(bad_date.sum())
    info["bad_date_sum"] = float(df.loc[bad_date, total_col].fillna(0).sum())
    if bad_date.any():
        info["tables"]["Строки без распознанной даты"] = (
            pd.DataFrame({
                "Дата (как в таблице)": raw_dates[bad_date],
                "Заказ": df.loc[bad_date, oid_col].astype(str) if oid_col in df else "",
                "Сумма": df.loc[bad_date, total_col],
            }).sort_values("Сумма", ascending=False).head(50)
        )

    # --- числа --------------------------------------------------------------
    money_cols = [c for c in (total_col, cols.get("cash"), cols.get("card")) if c and c in df.columns]
    bad_money = pd.Series(False, index=df.index)
    for c in money_cols:
        if c != total_col:
            df[c] = parse_money(df[c])
        bad_money |= df[c].isna()
    info["bad_money_rows"] = int(bad_money.sum())
    if bad_money.any():
        info["tables"]["Строки с нераспознанной суммой"] = (
            pd.DataFrame({
                "Заказ": df.loc[bad_money, oid_col].astype(str) if oid_col in df else "",
                "Дата": df.loc[bad_money, date_col],
                "Исходная сумма": raw[total_col][bad_money] if total_col in raw.columns else "",
            }).head(50)
        )

    df[total_col] = df[total_col].fillna(0.0)
    for c in money_cols:
        if c != total_col:
            df[c] = df[c].fillna(0.0)

    # --- мусорные строки ----------------------------------------------------
    junk = _blank_mask(df, [oid_col]) & df[total_col].eq(0)
    info["blank_rows"] = int(junk.sum())
    df = df[~junk]

    # --- ДУБЛИ --------------------------------------------------------------
    full_dup = df.duplicated(keep="first")
    info["full_dup_rows"] = int(full_dup.sum())
    info["full_dup_sum"] = float(df.loc[full_dup, total_col].sum())
    info["dup_rows"] = df.loc[full_dup].copy()
    df = df[~full_dup]

    # один order_id в нескольких РАЗНЫХ строках = потенциальная потеря выручки
    if oid_col in df.columns:
        oid = df[oid_col].astype("string").fillna("").str.strip()
        df[oid_col] = oid
        dup_oid = oid.ne("") & oid.duplicated(keep=False)
        conflict = df[dup_oid]
        info["order_id_conflict_rows"] = int(len(conflict))
        info["order_id_conflict_sum"] = float(conflict[total_col].sum())
        # Сколько денег молча удалит старый drop_duplicates(subset=[order_id], keep="first")
        first_sum = float(conflict.groupby(conflict[oid_col])[total_col].first().sum())
        info["order_id_dropped_sum"] = float(conflict[total_col].sum() - first_sum)
        if len(conflict):
            g = conflict.groupby(conflict[oid_col])
            grp = pd.DataFrame({
                "Строк": g[total_col].size(),
                "Сумма": g[total_col].sum(),
                "Первая строка": g[total_col].first(),
                "Уникальных сумм": g[total_col].nunique(),
            })
            grp["Потеряется при дедупе"] = grp["Сумма"] - grp["Первая строка"]
            info["tables"][
                "Повторяющиеся номера заказов (НЕ удалены — проверьте!)"
            ] = grp.sort_values("Потеряется при дедупе", ascending=False).head(50)

    # --- источники ----------------------------------------------------------
    src_col = cols.get("source")
    if src_col and src_col in df.columns:
        df[src_col] = df[src_col].map(normalize_source)
        info["tables"]["Источники"] = (
            df.groupby(src_col)
            .agg(Строк=(total_col, "size"), Сумма=(total_col, "sum"))
            .sort_values("Сумма", ascending=False)
        )

    info["rows_after"] = len(df)
    info["revenue_total"] = float(df[total_col].sum())
    return df, info


def prepare_items(raw: pd.DataFrame, cols: dict) -> tuple[pd.DataFrame, dict]:
    """Позиции заказов. Дубли по (заказ, блюдо) НЕ удаляем: это могут быть две порции."""
    df = _clean_columns(raw)
    date_col = cols["date"]
    qty_col = cols["qty"]
    sum_col = cols["item_sum"]

    info: dict = {"rows_raw": len(df), "tables": {}}

    has_date = date_col in df.columns
    info["has_date"] = has_date
    if has_date:
        df[date_col] = parse_dates(df[date_col])
        info["bad_date_rows"] = int(df[date_col].isna().sum())
    else:
        info["bad_date_rows"] = 0

    for c in (qty_col, sum_col):
        if c in df.columns:
            df[c] = parse_money(df[c])
        else:
            df[c] = 0.0
    info["bad_money_rows"] = int(df[qty_col].isna().sum() + df[sum_col].isna().sum())
    df[qty_col] = df[qty_col].fillna(0.0)
    df[sum_col] = df[sum_col].fillna(0.0)

    if cols["dish"] in df.columns:
        df[cols["dish"]] = (
            df[cols["dish"]].astype("string").fillna("")
            .str.replace(r"[\s\u00a0]+", " ", regex=True).str.strip()
        )
    if cols["order_id"] in df.columns:
        df[cols["order_id"]] = df[cols["order_id"]].astype("string").fillna("").str.strip()

    full_dup = df.duplicated(keep="first")
    info["full_dup_rows"] = int(full_dup.sum())
    info["full_dup_sum"] = float(df.loc[full_dup, sum_col].sum())
    info["dup_rows"] = df.loc[full_dup].copy()
    df = df[~full_dup]

    info["rows_after"] = len(df)
    info["items_total"] = float(df[sum_col].sum())
    return df, info


# --------------------------------------------------------------------------- #
#  ДИАГНОСТИКА
# --------------------------------------------------------------------------- #

DEDUPE_SCENARIOS = [
    ("полная строка", None),
    ("заказ + блюдо", ("order_id", "dish")),
    ("заказ + блюдо + сумма", ("order_id", "dish", "sum")),
    ("дата + блюдо + кол-во + сумма", ("date", "dish", "qty", "sum")),
    ("заказ + блюдо + кол-во", ("order_id", "dish", "qty")),
]


def dedupe_scenarios(items: pd.DataFrame, cols: dict) -> pd.DataFrame:
    """Проверяет, сколько денег останется при разных правилах дедупликации."""
    mapping = {
        "order_id": cols.get("order_id"),
        "dish": cols.get("dish"),
        "sum": cols.get("item_sum"),
        "qty": cols.get("qty"),
        "date": cols.get("date"),
    }
    rows = []
    for title, keys in DEDUPE_SCENARIOS:
        real = [mapping[k] for k in keys] if keys else None
        if real and not all(k in items.columns for k in real):
            continue
        d = items.drop_duplicates(subset=real, keep="first")
        rows.append({
            "Правило": title,
            "Строк было": len(items),
            "Строк стало": len(d),
            "Удалено строк": len(items) - len(d),
            "Сумма после": d[cols["item_sum"]].sum(),
        })
    return pd.DataFrame(rows)


def dedupe_scenarios_raw(raw: pd.DataFrame, cols: dict) -> pd.DataFrame:
    """То же, но на СЫРОМ листе — до того, как мы что-то удалили. Именно здесь
    видно, задвоена ли выгрузка."""
    df = raw.copy()
    for c in (cols["item_sum"], cols["qty"]):
        if c in df.columns:
            df[c] = parse_money(df[c])
    for c in (cols["order_id"], cols["dish"]):
        if c in df.columns:
            df[c] = df[c].astype("string").fillna("").str.strip()
    df = df.dropna(subset=[cols["item_sum"]])
    return dedupe_scenarios(df, cols)


def reconcile(
    orders_all: pd.DataFrame,
    orders_period: pd.DataFrame,
    items_period: pd.DataFrame,
    cols: dict,
    d1,
    d2,
) -> pd.DataFrame:
    """Сверка: заказы против позиций против оплат. Показывает расхождение в рублях."""
    total_col, sum_col = cols["total"], cols["item_sum"]
    cash_col, card_col = cols.get("cash"), cols.get("card")
    src_col = cols.get("source")
    oid_col = cols.get("order_id")

    sales = orders_period
    woff = orders_period.iloc[0:0]
    if src_col and src_col in orders_period.columns:
        wo = orders_period[src_col] == "списание"
        sales, woff = orders_period[~wo], orders_period[wo]

    rev = float(sales[total_col].sum())
    items_sum = float(items_period[sum_col].sum()) if len(items_period) else 0.0
    cnt = int(sales[oid_col].nunique()) if oid_col and oid_col in sales.columns else len(sales)
    avg = rev / cnt if cnt else 0.0

    rows: list[tuple[str, int | None, float]] = [
        ("Заказов в периоде (строк)", len(orders_period), float(orders_period[total_col].sum())),
        ("  из них списания", len(woff), float(woff[total_col].sum())),
        ("  из них продажи", len(sales), rev),
        ("Уникальных заказов", cnt, None),
        ("Средний чек, ₽", None, avg),
        ("Сумма позиций (items)", len(items_period), items_sum),
        ("Расхождение: позиции − заказы, ₽", None, items_sum - rev),
    ]
    if cash_col and cash_col in sales.columns and card_col and card_col in sales.columns:
        cash, card = float(sales[cash_col].sum()), float(sales[card_col].sum())
        rows += [
            ("Наличные", None, cash),
            ("Карта", None, card),
            ("Оплачено в СБИС (нал + карта)", None, cash + card),
            ("Не зафиксировано оплаты в СБИС — справочно", None, rev - cash - card),
        ]
    rows.append(("Выручка за всё время, все строки (вкл. списания)", len(orders_all),
                 float(orders_all[total_col].sum())))

    return pd.DataFrame(
        [{"Показатель": label,
          "Кол-во": "" if c is None else f"{c:,}".replace(",", " "),
          "Сумма ₽": v}
         for label, c, v in rows]
    )


def monthly(orders: pd.DataFrame, cols: dict) -> pd.DataFrame:
    date_col, total_col = cols["date"], cols["total"]
    src_col = cols.get("source")
    if date_col not in orders.columns or orders.empty:
        return pd.DataFrame()
    df = orders
    if src_col and src_col in df.columns:
        df = df[df[src_col] != "списание"]
    g = df.groupby(df[date_col].dt.to_period("M"))
    out = pd.DataFrame({
        "Выручка": g[total_col].sum(),
        "Заказов": g[cols["order_id"]].nunique() if cols["order_id"] in df else g[total_col].size(),
    })
    out["Средний чек"] = out["Выручка"] / out["Заказов"].replace(0, float("nan"))
    out.index = out.index.astype(str)
    out.index.name = "Месяц"
    return out.round(2)


# --------------------------------------------------------------------------- #
#  ДУБЛИ: разбор и даты позиций
# --------------------------------------------------------------------------- #

def items_vs_orders(items: pd.DataFrame, orders: pd.DataFrame, cols: dict) -> pd.DataFrame:
    """
    По каждому заказу: сумма его позиций против суммы самого заказа.
    Если колонки в порядке — отношения должны быть ≈ 1.
    """
    oid, isum, tot = cols["order_id"], cols["item_sum"], cols["total"]
    if items.empty or oid not in items.columns or oid not in orders.columns:
        return pd.DataFrame()
    per_order = items.groupby(oid)[isum].sum()
    base = orders.drop_duplicates(subset=[oid]).set_index(oid)[tot]
    j = pd.concat([base.rename("Заказ"), per_order.rename("Позиции")], axis=1, join="inner")
    if j.empty:
        return j
    j["Отношение"] = j["Позиции"] / j["Заказ"].replace(0, float("nan"))
    return j.sort_values("Отношение", ascending=False)


def items_check(orders: pd.DataFrame, items: pd.DataFrame, cols: dict) -> dict:
    j = items_vs_orders(items, orders, cols)
    if j.empty:
        return {"ok": False, "reason": "в листах нет общих номеров заказов"}
    ratio = j["Отношение"].dropna()
    close = ratio.sub(1).abs() < 0.01
    return {
        "ok": True,
        "orders": int(len(j)),
        "median": float(ratio.median()) if len(ratio) else float("nan"),
        "share_ok": float(close.mean()) if len(ratio) else 0.0,
        "worst": j.head(5),
    }


def dish_mix(items: pd.DataFrame, orders: pd.DataFrame, cols: dict) -> pd.DataFrame:
    """
    Ассортимент, устойчивый к раздутым позициям.

    Если строки позиций задвоены, абсолютные суммы по блюдам врут, но ДОЛИ внутри
    заказа сохраняются. Поэтому берём сумму каждого заказа (она из листа заказов,
    ей можно верить) и распределяем её по блюдам пропорционально их вкладу.
    Так доли по выручке остаются правильными даже на грязных позициях.
    """
    oid, isum = cols["order_id"], cols["item_sum"]
    dish, qty, tot = cols["dish"], cols["qty"], cols["total"]
    if items.empty or oid not in items.columns or oid not in orders.columns:
        return pd.DataFrame()

    base = orders.drop_duplicates(subset=[oid]).set_index(oid)[tot]
    df = items.copy()
    df["_order_total"] = df[oid].map(base)
    df = df[df["_order_total"].notna()]
    if df.empty:
        return pd.DataFrame()

    order_sum = df.groupby(oid)[isum].transform("sum")
    df["_rev"] = df[isum] / order_sum.replace(0, float("nan")) * df["_order_total"]
    df = df[df["_rev"].notna()]

    g = (df.groupby(dish)
         .agg(**{"Кол-во": (qty, "sum"), "Выручка": ("_rev", "sum")})
         .reset_index())
    if g.empty:
        return g
    g["Доля выручки"] = g["Выручка"] / g["Выручка"].sum()
    g["Доля кол-ва"] = g["Кол-во"] / g["Кол-во"].sum()
    return g.sort_values("Доля выручки", ascending=False)

def attach_dates_from_orders(
    items: pd.DataFrame, orders: pd.DataFrame, cols: dict
) -> tuple[pd.DataFrame, str | None]:
    """
    В листе позиций часто нет колонки с датой — тогда фильтр по периоду
    к ассортименту не применяется, и кажется, что суммы задвоены.
    Здесь дата подставляется из заказов по номеру.
    """
    d_col, oid = cols["date"], cols["order_id"]
    if d_col in items.columns:
        return items, None
    if oid not in items.columns or oid not in orders.columns:
        return items, ("В листе позиций нет ни даты, ни номера заказа — "
                       "период к ассортименту применить нельзя, показаны все данные.")

    mapping = orders.dropna(subset=[d_col]).groupby(oid)[d_col].first()
    out = items.copy()
    out[d_col] = out[oid].map(mapping)
    missing = int(out[d_col].isna().sum())
    note = (f"В листе позиций не было даты — подставил её из заказов по номеру. "
            f"Не нашлось даты для {missing} из {len(out)} строк.")
    return out, note


def duplicate_day_profile(orders: pd.DataFrame, o_info: dict, cols: dict) -> pd.DataFrame:
    """
    Раскладывает удалённые дубли по дням: сколько осталось и сколько выброшено.
    Если по дню суммы совпадают — значит день записан в таблицу дважды целиком.
    """
    dropped = o_info.get("dup_rows")
    d_col, t_col = cols["date"], cols["total"]
    if dropped is None or len(dropped) == 0 or d_col not in orders.columns:
        return pd.DataFrame()

    kept = orders.groupby(orders[d_col].dt.date)[t_col].agg(["size", "sum"])
    drp = dropped.groupby(dropped[d_col].dt.date)[t_col].agg(["size", "sum"])
    out = kept.join(drp, how="outer", lsuffix="_осталось", rsuffix="_удалено").fillna(0.0)
    out.columns = ["Строк осталось", "Сумма осталась", "Строк удалено", "Сумма удалена"]
    out["Похоже на дубль дня"] = (
        (out["Строк удалено"] > 0)
        & (out["Строк удалено"] == out["Строк осталось"])
        & ((out["Сумма удалена"] - out["Сумма осталась"]).abs() < 0.02)
    )
    out.index.name = "Дата"
    return out[out["Строк удалено"] > 0]


# --------------------------------------------------------------------------- #
#  КОНФИГ
#
#  Задача: не падать с KeyError, если в config.yaml ключ назван иначе.
#  Принимаем синонимы и вложенность, а если ключа правда нет — говорим
#  по-человечески, что именно лежит в файле.
# --------------------------------------------------------------------------- #

DEFAULT_COLUMNS = {
    "date": "Дата", "total": "Сумма", "cash": "Наличные", "card": "Карта",
    "source": "Источник", "order_id": "Заказ", "dish": "Блюдо",
    "qty": "Кол-во", "item_sum": "Сумма позиции",
}

_ALIASES: dict[str, tuple[str, ...]] = {
    "spreadsheet_id": ("spreadsheet_id", "spreadsheet", "sheet_id", "sheetid",
                       "google_sheet_id", "doc_id", "document_id", "table_id",
                       "spreadsheet_url", "sheet_url", "url", "ссылка", "id_таблицы"),
    "credentials_file": ("credentials_file", "credentials", "creds_file", "creds",
                         "service_account_file", "service_account", "json_key",
                         "key_file", "credentials_path", "google_credentials"),
    "client_name": ("client_name", "client", "name", "title", "название", "имя"),
    "login": ("login", "user", "username", "логин"),
    "password": ("password", "pass", "pwd", "пароль"),
    "sheet_orders": ("orders", "orders_sheet", "sheet_orders", "orders_sheet_name",
                     "заказы", "лист_заказов"),
    "sheet_items": ("items", "items_sheet", "sheet_items", "items_sheet_name",
                    "позиции", "лист_позиций", "состав"),
}
for _k in DEFAULT_COLUMNS:
    _ALIASES[f"col_{_k}"] = (_k, DEFAULT_COLUMNS[_k].lower())

REQUIRED_KEYS = ("spreadsheet_id",)


class ConfigError(ValueError):
    """Понятная человеку ошибка конфига."""


def _flatten(obj, prefix: str = "") -> dict:
    out: dict = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = f"{prefix}{k}"
            if isinstance(v, dict):
                out.update(_flatten(v, key + "."))
            else:
                out[key] = v
    return out


def _lookup(flat: dict, names: tuple[str, ...]):
    """Ищет значение сначала по полному пути, потом по последнему сегменту."""
    low = {str(k).lower(): v for k, v in flat.items()}
    for n in names:
        if n in low:
            return low[n], n
    for k, v in low.items():
        if k.rsplit(".", 1)[-1] in names:
            return v, k
    return None, None


def _lookup_loose(flat: dict, stem_words: tuple[str, ...], leaf_words: tuple[str, ...]):
    """Последняя попытка: лист 'id' внутри 'spreadsheet', 'file' внутри 'service_account'."""
    for k, v in flat.items():
        kl = str(k).lower()
        leaf = kl.rsplit(".", 1)[-1]
        if leaf in leaf_words and any(w in kl for w in stem_words):
            return v, k
    return None, None


def _extract_sheet_id(value: str) -> str:
    """Из ссылки вида .../spreadsheets/d/<ID>/edit достаёт ID."""
    m = re.search(r"/d/([a-zA-Z0-9_-]{20,})", value)
    if m:
        return m.group(1)
    m = re.search(r"[?&]id=([a-zA-Z0-9_-]{20,})", value)
    if m:
        return m.group(1)
    return value.strip()


def resolve_config(raw: dict | None) -> dict:
    """
    Возвращает нормализованный конфиг:
        client_name, login, password, spreadsheet_id, credentials_file,
        sheets{orders,items}, columns{date,...}, missing[], flat_keys[]
    Бросает ConfigError с перечнем найденных ключей, если чего-то не хватает.
    """
    raw = raw or {}
    flat = _flatten(raw)
    cfg: dict = {"missing": [], "flat_keys": sorted(flat.keys())}

    for key in ("spreadsheet_id", "credentials_file", "client_name", "login", "password"):
        value, found = _lookup(flat, _ALIASES[key])
        if value is None and key == "spreadsheet_id":
            value, found = _lookup_loose(flat, ("spread", "sheet", "табл"),
                                         ("id", "key", "url", "ссылка", "link"))
        if value is None and key == "credentials_file":
            value, found = _lookup_loose(flat, ("cred", "service", "google", "auth", "ключ"),
                                         ("file", "path", "json"))
        if value is None:
            if key == "credentials_file":
                # В облаке ключ приходит из Secrets, файл не нужен — не считаем ошибкой.
                value = "credentials.json"
            else:
                cfg["missing"].append(key)
                value = {"client_name": "Дашборд", "login": "admin", "password": "admin"}.get(key)
        cfg[key] = value
        cfg.setdefault("found_as", {})[key] = found

    if isinstance(cfg["spreadsheet_id"], str):
        cfg["spreadsheet_id"] = _extract_sheet_id(cfg["spreadsheet_id"])

    cfg["sheets"] = {}
    for key, logical in (("sheet_orders", "orders"), ("sheet_items", "items")):
        value, found = _lookup(flat, _ALIASES[key])
        cfg["sheets"][logical] = value
        cfg["found_as"][f"sheets.{logical}"] = found
        if value is None:
            cfg["missing"].append(f"sheets.{logical}")

    cfg["columns"] = {}
    for key in DEFAULT_COLUMNS:
        value, found = _lookup(flat, _ALIASES[f"col_{key}"])
        cfg["columns"][key] = value if value is not None else DEFAULT_COLUMNS[key]
        cfg["found_as"][f"columns.{key}"] = found

    if any(k in cfg["missing"] for k in REQUIRED_KEYS):
        raise ConfigError(format_config_problem(cfg))
    return cfg


def format_config_problem(cfg: dict) -> str:
    lines = ["В config.yaml не хватает обязательных ключей: "
             + ", ".join(k for k in cfg["missing"] if k in REQUIRED_KEYS), "",
             "Что реально нашлось в файле:"]
    for key in sorted(cfg.get("flat_keys") or []):
        lines.append(f"  • {key}")
    lines += [
        "",
        "Минимально нужны два поля:",
        '  spreadsheet_id: "1AbC…"      # из ссылки docs.google.com/spreadsheets/d/<<<ID>>>/edit',
        '  credentials_file: "credentials.json"',
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  АВТОПОДБОР КОЛОНОК
# --------------------------------------------------------------------------- #

_COLUMN_HINTS: dict[str, tuple[str, ...]] = {
    "date": ("дата", "дата заказа", "дата чека", "дата продажи", "date", "datetime",
             "дата время", "дата/время"),
    "total": ("сумма", "итого", "сумма заказа", "выручка", "total", "к оплате", "стоимость"),
    "cash": ("наличные", "нал", "наличка", "cash", "наличными"),
    "card": ("карта", "картой", "безнал", "безналичные", "card", "терминал"),
    "source": ("источник", "канал", "откуда", "source", "канал продажи", "тип заказа"),
    "order_id": ("заказ", "номер заказа", "id заказа", "order", "order_id", "чек",
                 "номер чека", "id"),
    "dish": ("блюдо", "позиция", "наименование", "товар", "номенклатура", "dish",
             "product", "название"),
    "qty": ("кол-во", "количество", "колво", "qty", "quantity", "шт", "порций"),
    "item_sum": ("сумма позиции", "сумма", "стоимость", "итого", "item_sum",
                 "сумма блюда", "стоимость позиции"),
}


def _norm_name(value) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", " ", str(value).lower().replace("ё", "е")).strip()


def auto_map_columns(orders: pd.DataFrame, items: pd.DataFrame | None, cols: dict) -> tuple[dict, list[str]]:
    """
    Если заданной в конфиге колонки нет в таблице, пытается найти её по синонимам.
    Возвращает (новый cols, список пояснений). Ничего не делает молча.
    """
    out = dict(cols)
    notes: list[str] = []
    # какие колонки логичнее искать в листе позиций, а не в заказах
    prefer_items = {"dish", "qty", "item_sum"}

    for key, hints in _COLUMN_HINTS.items():
        current = out.get(key)
        present = any(df is not None and current in df.columns for df in (orders, items)) if current else False
        if present:
            continue
        frames = (items, orders) if key in prefer_items else (orders, items)
        found = None
        for df in frames:
            if df is None:
                continue
            normalized = {_norm_name(c): c for c in df.columns}
            for h in hints:
                if _norm_name(h) in normalized:
                    found = normalized[_norm_name(h)]
                    break
            if found:
                break
        if found:
            notes.append(f"Колонка «{key}»: в конфиге «{current}», в таблице нашлась «{found}» — использую её.")
            out[key] = found
        else:
            actual = list(orders.columns) if orders is not None else []
            notes.append(f"Колонка «{key}» НЕ найдена (в конфиге «{current}»). "
                         f"Колонки в листе заказов: {actual}")
    return out, notes

