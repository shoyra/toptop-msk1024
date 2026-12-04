# -*- coding: utf-8 -*-
"""Интерфейс Streamlit: контроль отгрузки, поставка MSK-1024."""
import json
import os

import pandas as pd
import streamlit as st

import agent
import bitrix
from engine import apply_events, evaluate_sla, init_state, visible_shipping_decision

st.set_page_config(page_title="Контроль отгрузки: MSK-1024", layout="wide")
st.title("Контроль отгрузки: Московский склад (Поставка MSK-1024)")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _secret(name: str) -> str:
    """Читает секрет Streamlit, если файл secrets существует."""
    try:
        return st.secrets.get(name)
    except Exception:
        return None


def load_default_rules() -> dict:
    with open(os.path.join(BASE_DIR, "rules.json"), encoding="utf-8") as f:
        return json.load(f)


def get_rules() -> dict:
    if "rules" not in st.session_state:
        st.session_state["rules"] = load_default_rules()
    return st.session_state["rules"]


def get_state() -> dict:
    if "state" not in st.session_state:
        st.session_state["state"] = init_state(get_rules())
    return st.session_state["state"]


# ---------- Боковая панель ----------
st.sidebar.header("Настройки ИИ-агента")
base_url = st.sidebar.text_input(
    "API Base URL",
    value=os.getenv("BASE_URL") or _secret("BASE_URL") or "https://openrouter.ai/api/v1",
)
api_key = st.sidebar.text_input(
    "API Key",
    type="password",
    value=os.getenv("API_KEY") or _secret("API_KEY") or "",
)
model = st.sidebar.text_input(
    "Model",
    value=os.getenv("MODEL") or _secret("MODEL") or "openrouter/free",
)

st.sidebar.header("Симулятор времени")
time_options = {
    "12:00 (до всех дедлайнов)": "12:00",
    "15:00 (просрочка WB 14:00)": "15:00",
    "17:00 (просрочка WB и Розницы 16:00)": "17:00",
    "19:00 (после всех дедлайнов)": "19:00",
}
selected_time_label = st.sidebar.selectbox("Текущее время на складе", list(time_options.keys()), index=0)
current_time = time_options[selected_time_label]

st.sidebar.header("Интеграция Bitrix24 (опционально)")
bitrix_webhook_url = st.sidebar.text_input(
    "Bitrix24 Webhook URL",
    type="password",
    value=os.getenv("BITRIX_WEBHOOK_URL") or _secret("BITRIX_WEBHOOK_URL") or "",
)
bitrix_responsible_id = st.sidebar.text_input(
    "ID ответственного",
    value=os.getenv("BITRIX_RESPONSIBLE_ID") or _secret("BITRIX_RESPONSIBLE_ID") or "1",
)
bitrix_manager_id = st.sidebar.text_input(
    "ID руководителя (наблюдатель)",
    value=os.getenv("BITRIX_MANAGER_ID") or _secret("BITRIX_MANAGER_ID") or "2",
)

if st.sidebar.button("Сбросить поставку к исходному плану"):
    st.session_state.pop("state", None)
    st.session_state.pop("rules", None)
    st.session_state.pop("last_result", None)
    st.session_state.pop("message_input", None)
    st.session_state.pop("sla_bitrix_links", None)
    st.session_state.pop("bitrix_errors", None)
    st.rerun()

rules = get_rules()
state = get_state()
notifications = evaluate_sla(state, current_time)

for bitrix_error in st.session_state.get("bitrix_errors", []):
    st.warning(bitrix_error)

# ---------- Метрики ----------
ready_closed = sum(1 for b in state["boxes"] if b["status"] in {"Готово к отгрузке", "Отгружено перевозчику", "Принято на хранение"})
problems = sum(1 for b in state["boxes"] if b["status"] in {"Требует проверки", "Инцидент: недостача"})
breaches = len(notifications)

c1, c2, c3, c4 = st.columns(4)
c1.metric("Всего коробок", len(state["boxes"]))
c2.metric("Можно отправлять / Закрыто", ready_closed)
c3.metric("Требуют проверки / Инциденты", problems)
c4.metric("Просрочки SLA", breaches)

st.divider()

# ---------- Блок 1: входящее сообщение ----------
st.subheader("1. Входящее сообщение")
sender = st.selectbox("Отправитель", ["Склад", "Перевозчик", "Другое"], key="sender")


def preset_warehouse():
    st.session_state["sender"] = "Склад"
    st.session_state["message_input"] = "Четыре коробки для Wildberries пришли, на одной не читается штрихкод. На хранение приняли две"


def preset_carrier():
    st.session_state["sender"] = "Перевозчик"
    st.session_state["message_input"] = "В розницу забрал одну коробку, второй на выдаче не было"


col_a, col_b = st.columns(2)
col_a.button("Вставить тест 1 (Склад)", on_click=preset_warehouse)
col_b.button("Вставить тест 2 (Перевозчик)", on_click=preset_carrier)

message_text = st.text_area("Текст сообщения", key="message_input", height=80)

if st.button("Обработать сообщение", type="primary"):
    parsed = agent.parse_message(sender, message_text, api_key, base_url, model)
    if "error" in parsed:
        st.error(parsed["error"])
    else:
        apply_events(state, parsed, sender, message_text, rules, current_time)
        bitrix_errors = []
        if bitrix_webhook_url:
            for task in state["tasks"]:
                if task.get("bitrix_url"):
                    continue
                title = f"[{task['box_id']} / {task['channel']}] {task['title']}"
                description = (
                    f"Поставка: MSK-1024\n"
                    f"Коробка: {task['box_id']}\n"
                    f"Канал: {task['channel']}\n"
                    f"Ответственный: {task['assignee']}\n"
                    f"Эскалация: {task['escalation_to']}\n"
                    f"SLA задачи: {task['sla_minutes']} минут\n"
                    f"Детали из сообщения: {task['details']}"
                )
                result = bitrix.create_task(
                    bitrix_webhook_url,
                    title,
                    description,
                    bitrix_responsible_id,
                    bitrix_manager_id,
                )
                if "error" in result:
                    bitrix_errors.append(f"{task['task_id']}: {result['error']}")
                else:
                    task["bitrix_task_id"] = result["task_id"]
                    task["bitrix_url"] = result["url"]
        st.session_state["bitrix_errors"] = bitrix_errors
        st.session_state["last_result"] = parsed
        st.rerun()

if st.session_state.get("last_result"):
    last = st.session_state["last_result"]
    st.success(f"ИИ-агент разобрал сообщение: {last.get('summary', '')}")
    st.json(last)

st.divider()

# ---------- Блок 2: реестр коробок ----------
st.subheader("2. Реестр коробок поставки MSK-1024")


def status_icon(status: str, breached: bool) -> str:
    if breached:
        return "🔴"
    if status in {"Готово к отгрузке", "Отгружено перевозчику", "Принято на хранение"}:
        return "🟢"
    if status in {"Требует проверки", "Инцидент: недостача"}:
        return "🟠"
    return "⚪"


rows = []
for b in state["boxes"]:
    decision = visible_shipping_decision(b)
    rows.append({
        "Box_ID": b["box_id"],
        "Канал": b["channel"],
        "Тип обработки": b["handling_type"],
        "Текущий статус": b["status"],
        "Что делаем с коробкой": f"{status_icon(b['status'], b['sla_breached'])} {decision}",
        "SLA": b["sla_deadline"],
        "Просрочка SLA": "Да" if b["sla_breached"] else "Нет",
        "Кто занимается": b["assigned_to"],
    })
st.dataframe(
    pd.DataFrame(rows),
    width="stretch",
    hide_index=True,
    column_config={
        "Что делаем с коробкой": st.column_config.TextColumn(
            "Что делаем с коробкой",
            width=420,
        ),
    },
)

st.divider()

# ---------- Блок 3: задачи и эскалации ----------
st.subheader("3. Задачи и уведомления")
col_tasks, col_notif = st.columns(2)


def markdown_cell(value) -> str:
    """Экранирует значение для Markdown-таблицы."""
    return str(value).replace("\n", " ").replace("|", "\\|")


with col_tasks:
    st.markdown("**Поставленные задачи ответственным**")
    if state["tasks"]:
        task_table = [
            "| Task_ID | Коробка | Задача | Ответственный | Эскалация | SLA (мин) | Статус |",
            "| --- | --- | --- | --- | --- | ---: | --- |",
        ]
        for task in state["tasks"]:
            task_id = markdown_cell(task["task_id"])
            if task.get("bitrix_url"):
                task_id = f"[{task_id}]({task['bitrix_url']})"
            task_table.append(
                "| {task_id} | {box_id} | {title} | {assignee} | {escalation} | {sla} | {status} |".format(
                    task_id=task_id,
                    box_id=markdown_cell(task["box_id"]),
                    title=markdown_cell(task["title"]),
                    assignee=markdown_cell(task["assignee"]),
                    escalation=markdown_cell(task["escalation_to"]),
                    sla=markdown_cell(task["sla_minutes"]),
                    status=markdown_cell(task["status"]),
                )
            )
        st.markdown("\n".join(task_table))
        st.caption("Если задача создана в Bitrix24, её Task_ID является ссылкой.")
    else:
        st.info("Активных задач нет")

with col_notif:
    st.markdown("**Уведомления и эскалации по SLA**")
    sla_bitrix_links = st.session_state.setdefault("sla_bitrix_links", {})
    if notifications:
        button_help = None
        if not bitrix_webhook_url:
            button_help = "Укажите Bitrix24 Webhook URL в боковой панели"
        if st.button(
            "Создать задачи по просрочкам SLA в Bitrix24",
            disabled=not bitrix_webhook_url,
            help=button_help,
        ):
            bitrix_errors = []
            for notification in notifications:
                box_id = notification["box_id"]
                if box_id in sla_bitrix_links:
                    continue
                title = (
                    f"[ПРОСРОЧКА SLA] Коробка {box_id} ({notification['channel']}) - "
                    f"нет подтверждения к {notification['sla_deadline']}"
                )
                description = (
                    f"Поставка: MSK-1024\n"
                    f"Коробка: {box_id}\n"
                    f"Канал: {notification['channel']}\n"
                    f"Дедлайн: {notification['sla_deadline']}\n"
                    f"Ответственный: {notification['notify_responsible']}\n"
                    f"Руководитель: {notification['notify_manager']}"
                )
                result = bitrix.create_task(
                    bitrix_webhook_url,
                    title,
                    description,
                    bitrix_responsible_id,
                    bitrix_manager_id,
                )
                if "error" in result:
                    bitrix_errors.append(f"{box_id}: {result['error']}")
                else:
                    sla_bitrix_links[box_id] = {
                        "task_id": result["task_id"],
                        "url": result["url"],
                    }
            st.session_state["bitrix_errors"] = bitrix_errors
            st.rerun()

        for n in notifications:
            notification_text = (
                f"Коробка {n['box_id']} ({n['channel']}): нет подтверждения к {n['sla_deadline']}. "
                f"Уведомлены: ответственный {n['notify_responsible']} и руководитель {n['notify_manager']}"
            )
            bitrix_link = sla_bitrix_links.get(n["box_id"])
            if bitrix_link:
                notification_text += (
                    f"\n\nЗадача в Bitrix24: "
                    f"[Открыть задачу #{bitrix_link['task_id']}]({bitrix_link['url']})"
                )
            st.error(notification_text)
    else:
        st.success("Нарушений SLA нет")

st.divider()

# ---------- Блок 4: лог агента и редактирование правил ----------
st.subheader("4. Прозрачность работы")

with st.expander("Лог работы ИИ-агента (JSON и применённые правила)"):
    if state["logs"]:
        for entry in reversed(state["logs"]):
            st.markdown(f"**{entry['time']} · {entry['sender']}:** {entry['raw_message']}")
            st.json(entry["parsed_json"])
            st.caption(f"Обновлены коробки: {', '.join(entry['updated_boxes']) or 'нет'}")
    else:
        st.info("Сообщений пока не обрабатывалось")

with st.expander("Бизнес-правила (rules.json) - редактирование на лету"):
    rules_text = st.text_area("rules.json", value=json.dumps(rules, ensure_ascii=False, indent=2), height=320)
    if st.button("Применить изменённые правила"):
        try:
            new_rules = json.loads(rules_text)
            if "initial_plan" not in new_rules or "event_rules" not in new_rules:
                st.error("В rules.json обязательны блоки initial_plan и event_rules")
            else:
                st.session_state["rules"] = new_rules
                st.success("Правила применены. Следующее сообщение обработается по новым правилам.")
        except json.JSONDecodeError as exc:
            st.error(f"Невалидный JSON: {exc}")
