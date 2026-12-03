# -*- coding: utf-8 -*-
"""Опциональная интеграция прототипа с задачами Bitrix24."""
from urllib.parse import urlparse

import requests


def create_task(webhook_url: str, title: str, description: str,
                responsible_id: int, auditor_id: int) -> dict:
    """Создаёт задачу в Bitrix24 и возвращает её ID и прямую ссылку."""
    webhook_url = (webhook_url or "").strip()
    if not webhook_url:
        return {"error": "Не указан Bitrix24 Webhook URL."}
    # Принимаем и базовый URL вебхука, и скопированный адрес profile.json.
    if webhook_url.rstrip("/").endswith("/profile.json"):
        webhook_url = webhook_url.rstrip("/").rsplit("/", 1)[0] + "/"

    try:
        responsible_id = int(responsible_id)
    except (TypeError, ValueError):
        return {"error": "ID ответственного должен быть целым числом."}

    fields = {
        "TITLE": title,
        "DESCRIPTION": description,
        "RESPONSIBLE_ID": responsible_id,
    }
    if auditor_id not in (None, ""):
        try:
            auditor_id = int(auditor_id)
            if auditor_id != responsible_id:
                fields["AUDITORS"] = [auditor_id]
        except (TypeError, ValueError):
            return {"error": "ID руководителя должен быть целым числом."}

    endpoint = f"{webhook_url.rstrip('/')}/tasks.task.add.json"
    try:
        response = requests.post(endpoint, json={"fields": fields}, timeout=10)
    except requests.RequestException as exc:
        return {
            "error": f"Не удалось связаться с Bitrix24 ({type(exc).__name__}). "
                     "Проверьте URL вебхука и доступность портала."
        }

    try:
        data = response.json()
    except ValueError:
        if not response.ok:
            return {"error": f"Bitrix24 вернул HTTP {response.status_code}. Проверьте URL вебхука и право task."}
        return {"error": "Bitrix24 вернул ответ не в формате JSON."}

    if data.get("error"):
        detail = data.get("error_description") or data["error"]
        return {"error": f"Bitrix24 не создал задачу: {detail}"}
    if not response.ok:
        return {"error": f"Bitrix24 вернул HTTP {response.status_code}. Проверьте URL вебхука и право task."}

    try:
        task_id = str(data["result"]["task"]["id"])
    except (KeyError, TypeError):
        return {"error": f"Bitrix24 не вернул ID задачи. Ответ: {data}"}

    parsed = urlparse(webhook_url)
    portal_base = f"{parsed.scheme}://{parsed.netloc}"
    task_url = f"{portal_base}/company/personal/user/{responsible_id}/tasks/task/view/{task_id}/"
    return {"task_id": task_id, "url": task_url}
