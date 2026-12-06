import sys
from datetime import date
from pathlib import Path

STREAMLIT_DIR = Path(__file__).resolve().parent.parent
for path in (str(STREAMLIT_DIR), str(STREAMLIT_DIR.parent.parent)):
    if path in sys.path:
        sys.path.remove(path)
    sys.path.insert(0, path)

import pandas as pd
import plotly.express as px
import streamlit as st
from psycopg2 import errors

from app.data_quality import run_quality_checks
from utils import query_postgres


LAYERS = ["SOURCE", "STAGING", "ODS", "DDS", "DM"]
STATUS_LABELS = {
    "passed": "Пройдена",
    "failed": "Не пройдена",
    "not_executed": "Не выполнена",
}
STATUS_COLORS = ["#16846b", "#c34445", "#956400"]
STATUS_BACKGROUNDS = {
    "Пройдена": "",
    "Не пройдена": "background-color: #ffe3e1; color: #881d23",
    "Не выполнена": "background-color: #fff0d1; color: #6a4200",
}

st.set_page_config(page_title="Контроль качества данных", layout="wide")
st.title("Контроль качества данных")
st.caption("SOURCE → STAGING → ODS → DDS → DM")

with st.expander("Запустить проверки"):
    st.caption("Запускайте после завершения загрузок. SOURCE и STAGING проверяются целиком.")
    with st.form("quality_check"):
        start_col, end_col = st.columns(2)
        p_sdt = start_col.date_input("Начало периода", date(2024, 1, 1))
        p_edt = end_col.date_input("Конец периода", date(2024, 6, 30))
        submitted = st.form_submit_button("Выполнить проверки")
    if submitted:
        try:
            with st.spinner("Выполняются проверки качества"):
                run_id, _ = run_quality_checks(p_sdt, p_edt)
            query_postgres.clear()
            st.session_state["quality_selected_run"] = run_id
            st.success("Результаты нового запуска сохранены.")
        except Exception as error:
            st.error(f"Запуск не сохранён. {error}")

if st.button("Обновить историю"):
    query_postgres.clear()

try:
    results = query_postgres("""
        SELECT run_id::text, executed_at, check_name, layer, p_sdt, p_edt,
               actual, status, details, run_label
        FROM quality.check_results
        ORDER BY executed_at DESC, check_code
    """)
except Exception as error:
    if any(isinstance(cause, errors.UndefinedTable) for cause in (error, error.__cause__)):
        st.info("Таблица результатов ещё не создана. Она появится при первом запуске проверок.")
    else:
        st.error(f"Не удалось загрузить результаты из PostgreSQL. {error}")
    st.stop()

if results.empty:
    st.info("История пока пуста. Запустите проверки после загрузки данных.")
    st.stop()

results["Статус"] = results["status"].map(STATUS_LABELS)
results["executed_at"] = pd.to_datetime(results["executed_at"], utc=True)
for field in ("p_sdt", "p_edt"):
    results[field] = pd.to_datetime(results[field])
runs = results.groupby("run_id", sort=False).agg(
    completed_at=("executed_at", "max"),
    label=("run_label", "first"),
    p_sdt=("p_sdt", "min"),
    p_edt=("p_edt", "max"),
)
runs = runs.sort_values("completed_at", ascending=False)
run_labels = {
    run_id: f"{row.completed_at:%d.%m.%Y %H:%M:%S UTC} · {row.label} · {run_id[:8]}"
    for run_id, row in runs.iterrows()
}

run_col, layer_col = st.columns([2, 1])
if st.session_state.get("quality_selected_run") not in runs.index:
    st.session_state["quality_selected_run"] = runs.index[0]
selected_run = run_col.selectbox(
    "Запуск проверок", runs.index, format_func=run_labels.get, key="quality_selected_run"
)
selected_layers = layer_col.multiselect("Слои хранилища", LAYERS, default=LAYERS)
filtered_history = results[results["layer"].isin(selected_layers)]
selected = filtered_history[filtered_history["run_id"] == selected_run].copy()
run = runs.loc[selected_run]
st.caption(f"Период запуска: {run.p_sdt:%d.%m.%Y} — {run.p_edt:%d.%m.%Y}. Даты периода включены.")

counts = selected["status"].value_counts()
passed, failed, skipped = (counts.get(status, 0) for status in STATUS_LABELS)
determinate = passed + failed
rate = f"{passed / determinate:.1%}" if determinate else "—"
for column, (label, value) in zip(st.columns(5), [
    ("Выполнено", determinate),
    ("Пройдено", passed),
    ("Не пройдено", failed),
    ("Не выполнено", skipped),
    ("Доля пройденных", rate),
]):
    column.metric(label, value)
st.caption(
    f"В запуске запланировано проверок по выбранным слоям: {len(selected)}. "
    "Доля пройденных считается среди проверок с определённым результатом "
    "и характеризует работу контроля качества."
)

if selected.empty:
    st.info("Выберите слои, чтобы увидеть результаты проверок.")
    st.stop()

status_colors = dict(zip(STATUS_LABELS.values(), STATUS_COLORS))
by_layer = selected.groupby(["layer", "Статус"]).size().reset_index(name="count")
st.subheader("Результаты по слоям")
st.plotly_chart(px.bar(
    by_layer, x="layer", y="count",
    labels={"layer": "Слой", "count": "Количество проверок"},
    color="Статус", color_discrete_map=status_colors,
    category_orders={"layer": LAYERS, "Статус": list(STATUS_LABELS.values())},
), use_container_width=True)

st.subheader("Проверки выбранного запуска")
only_issues = st.checkbox("Показать только нарушения и невыполненные проверки")
rows = selected[selected["status"] != "passed"] if only_issues else selected
table = rows.assign(
    period=rows.apply(
        lambda row: f"{row.p_sdt:%d.%m.%Y} — {row.p_edt:%d.%m.%Y}"
        if pd.notna(row.p_sdt) else "Весь объём", axis=1
    ) if not rows.empty else pd.Series(dtype=str),
    values=rows["actual"].map(
        lambda values: " · ".join(f"{key} = {value:,}" for key, value in values.items())
        if values else "—"
    ),
    time=rows["executed_at"].dt.strftime("%H:%M:%S UTC"),
)[["layer", "check_name", "Статус", "period", "values", "time", "details"]].rename(columns={
    "layer": "Слой", "check_name": "Проверка", "period": "Период", "values": "Фактические значения",
    "time": "Время", "details": "Пояснение",
})
if table.empty:
    st.info("В выбранных слоях все проверки пройдены.")
else:
    st.dataframe(table.style.map(STATUS_BACKGROUNDS.get, subset=["Статус"]), hide_index=True)

st.subheader("Выводы по запуску")
for layer in selected_layers:
    layer_results = selected[selected["layer"] == layer]
    if layer_results.empty:
        continue
    violations = layer_results[layer_results["status"] == "failed"]
    incomplete = layer_results[layer_results["status"] == "not_executed"]
    if not violations.empty:
        for row in violations.itertuples():
            st.error(f"{layer} · {row.check_name}. {row.details}")
    if not incomplete.empty:
        st.warning(f"{layer} · Без результата: " + ", ".join(incomplete["check_name"]) + ".")
    if violations.empty and incomplete.empty:
        st.success(f"{layer} · Все проверки пройдены.")

st.subheader("История запусков")
history = filtered_history.groupby(["run_id", "Статус"]).size().reset_index(name="count")
history["Запуск"] = history["run_id"].map(run_labels)
st.plotly_chart(px.bar(
    history, x="Запуск", y="count", hover_data=["run_id"],
    color="Статус", color_discrete_map=status_colors, labels={"count": "Количество проверок"},
    category_orders={"Запуск": [run_labels[r] for r in reversed(runs.index)],
                     "Статус": list(STATUS_LABELS.values())},
), use_container_width=True)

history_table = (
    filtered_history.groupby(["run_id", "Статус"]).size().unstack(fill_value=0)
    .reindex(columns=STATUS_LABELS.values(), fill_value=0)
)
history_table = runs.join(history_table, how="inner").reset_index()
history_table["Период"] = (
    history_table["p_sdt"].dt.strftime("%d.%m.%Y") + " — " +
    history_table["p_edt"].dt.strftime("%d.%m.%Y")
)
history_table["Проверки с результатом"] = history_table["Пройдена"] + history_table["Не пройдена"]
history_table["Доля пройденных"] = history_table.apply(
    lambda row: f"{row['Пройдена'] / row['Проверки с результатом']:.1%}"
    if row["Проверки с результатом"] else "—", axis=1
)
st.dataframe(history_table.rename(columns={
    "run_id": "ID запуска", "completed_at": "Завершён (UTC)", "label": "Сценарий",
})[["Завершён (UTC)", "Сценарий", "Период", *STATUS_LABELS.values(),
    "Доля пройденных", "ID запуска"]], hide_index=True)
