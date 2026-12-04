# -*- coding: utf-8 -*-
"""Детерминированный движок правил.

ИИ-агент (agent.py) только разбирает текст в JSON. Этот модуль
обновляет статусы коробок, создаёт задачи и проверяет SLA строго
по rules.json. Никаких обращений к LLM здесь нет.
"""

CLOSED_STATUSES = {"Отгружено перевозчику", "Принято на хранение"}
WAITING_STATUSES = {"Ожидает приёмки", "Ожидает выдачи"}
PROBLEM_STATUSES = {"Требует проверки", "Инцидент: недостача"}


def init_state(rules: dict) -> dict:
    """Инициализирует состояние поставки из rules["initial_plan"]."""
    boxes = []
    for box_id, info in rules["initial_plan"].items():
        boxes.append({
            "box_id": box_id,
            "channel": info["channel"],
            "handling_type": info["handling_type"],
            "status": info["status"],
            "shipping_decision": "-",
            "sla_deadline": info["sla_deadline"],
            "responsible": info["responsible"],
            "escalation_manager": info["escalation_manager"],
            "sla_breached": False,
            "assigned_to": info["responsible"],
        })
    return {"boxes": boxes, "tasks": [], "logs": [], "task_seq": 0}


def visible_shipping_decision(box: dict) -> str:
    """Возвращает понятное следующее действие для реестра коробок."""
    decision = str(box.get("shipping_decision") or "").strip()
    if not box.get("sla_breached") or decision not in {"", "-"}:
        return decision

    stage_actions = {
        "Ожидает приёмки": "Подтвердить приёмку или указать причину задержки",
        "Ожидает выдачи": "Подтвердить выдачу или указать причину задержки",
    }
    return stage_actions.get(
        box.get("status"),
        "Подтвердить этап или указать причину задержки",
    )


def _next_task_id(state: dict) -> str:
    state["task_seq"] += 1
    return f"TSK-{state['task_seq']:03d}"


def _pick_boxes(state: dict, channel: str, count: int, event_type: str) -> list:
    """Находит count подходящих коробок канала, ещё не закрытых.

    Приоритет: сначала ожидающие, затем «Готово к отгрузке»
    (актуально для picked_up и missing_box).
    """
    pool = [b for b in state["boxes"]
            if b["channel"] == channel
            and b["status"] not in CLOSED_STATUSES
            and b["status"] not in PROBLEM_STATUSES]
    waiting = [b for b in pool if b["status"] in WAITING_STATUSES]
    ready = [b for b in pool if b["status"] == "Готово к отгрузке"]
    ordered = waiting + ready
    return ordered[:count]


def apply_events(state: dict, parsed: dict, sender: str, raw_message: str,
                 rules: dict, current_time: str) -> dict:
    """Применяет события из JSON агента к состоянию поставки.

    Страховка от двойного счёта: для каждого канала, если суммарное
    количество событий больше числа доступных коробок, сначала
    применяются инцидентные события (create_task == true), затем штатные.
    """
    events = parsed.get("events", [])
    by_channel = {}
    for ev in events:
        channel = ev.get("channel")
        # Жёсткое правило: приёмка на хранение относится только к коробкам
        # хранения, даже если LLM ошиблась в канале события.
        if ev.get("event_type") == "accepted_storage":
            channel = "Хранение"
        by_channel.setdefault(channel, []).append(ev)

    updated = []
    for channel, ch_events in by_channel.items():
        available = len(_pick_boxes(state, channel, 99, ""))
        total = sum(max(1, int(e.get("count", 1))) for e in ch_events)
        ordered = ch_events
        if total > available:
            incidents = [e for e in ch_events if rules.get("event_rules", {}).get(e.get("event_type"), {}).get("create_task")]
            routine = [e for e in ch_events if not rules.get("event_rules", {}).get(e.get("event_type"), {}).get("create_task")]
            ordered = incidents + routine

        for ev in ordered:
            event_type = ev.get("event_type")
            rule = rules.get("event_rules", {}).get(event_type)
            if not rule:
                rule = rules.get("event_rules", {}).get("other_issue") or {}
                event_type = "other_issue"
            count = max(1, int(ev.get("count", 1)))
            boxes = _pick_boxes(state, channel, count, event_type)
            for box in boxes:
                box["status"] = rule.get("new_box_status", "Требует проверки")
                box["shipping_decision"] = rule.get("shipping_decision", "Требует проверки (ручной разбор)")
                if rule.get("create_task", False):
                    box["assigned_to"] = rule.get("task_assignee", "Начальник смены склада")
                updated.append(box["box_id"])
                if rule.get("create_task", False):
                    state["tasks"].append({
                        "task_id": _next_task_id(state),
                        "box_id": box["box_id"],
                        "channel": channel,
                        "title": rule.get("task_title_template", "Разобрать инцидент"),
                        "details": ev.get("details", ""),
                        "assignee": rule.get("task_assignee", "Начальник смены склада"),
                        "escalation_to": rule.get("escalation_to", "Руководитель логистики"),
                        "sla_minutes": rule.get("task_sla_minutes", 60),
                        "created_at": current_time,
                        "status": "Открыта",
                    })

    state["logs"].append({
        "time": current_time,
        "sender": sender,
        "raw_message": raw_message,
        "parsed_json": parsed,
        "updated_boxes": updated,
    })
    return state


def evaluate_sla(state: dict, current_time: str) -> list:
    """Проверяет SLA коробок на текущее время, формирует уведомления.

    Просрочка: время больше sla_deadline, а статус всё ещё ожидающий.
    Уведомление уходит одновременно ответственному и руководителю.
    """
    notifications = []
    for box in state["boxes"]:
        breached = current_time > box["sla_deadline"] and box["status"] in WAITING_STATUSES
        box["sla_breached"] = breached
        if breached:
            notifications.append({
                "box_id": box["box_id"],
                "channel": box["channel"],
                "sla_deadline": box["sla_deadline"],
                "notify_responsible": box["responsible"],
                "notify_manager": box["escalation_manager"],
                "reason": f"Нет подтверждения к сроку {box['sla_deadline']}",
            })
    return notifications
