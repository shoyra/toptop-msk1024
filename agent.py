# -*- coding: utf-8 -*-
"""ИИ-агент: разбор свободного текста сообщения в строгий JSON через LLM.

Контур ИИ отделён от детерминированных правил: этот модуль только
извлекает факты из текста. Все статусы, задачи и проверки SLA
выполняет engine.py на основе rules.json.
"""
from openai import OpenAI

SYSTEM_PROMPT = """Ты - ИИ-агент склада. Разбираешь свободные текстовые сообщения от склада и перевозчика и возвращаешь ТОЛЬКО валидный JSON без пояснений и без markdown-разметки.

Строгий формат ответа:
{
  "summary": "Краткое резюме сообщения в 1 предложении",
  "events": [
    {
      "channel": "Wildberries | Розница | Хранение | Ozon | Lamoda | Корнеры",
      "event_type": "arrived_ok | accepted_storage | picked_up | barcode_unreadable | missing_box | damaged_or_weight_mismatch | other_issue",
      "count": 1,
      "details": "Точный факт из сообщения"
    }
  ]
}

Правила:
1. channel - только из списка значений выше. Если канал неясен, выбери ближайший по смыслу, при полной неясности используй "other_issue" в event_type.
2. event_type - только из списка значений выше:
   - arrived_ok: коробки канала прибыли и приняты без проблем
   - accepted_storage: коробки приняты на хранение
   - picked_up: перевозчик забрал коробки
   - barcode_unreadable: у коробки не читается штрихкод
   - missing_box: коробки не хватает на приёмке или выдаче
   - damaged_or_weight_mismatch: повреждение упаковки или расхождение веса
   - other_issue: любой другой сбой
3. АЛГОРИТМ ПОДСЧЁТА, выполняй строго по шагам:
   Шаг 1. Выпиши для каждого канала, сколько ВСЕГО коробок упомянуто в сообщении (например: Wildberries - 4, Хранение - 2).
   Шаг 2. Выпиши проблемные коробки по типам проблем (например: 1 коробка Wildberries с нечитаемым штрихкодом).
   Шаг 3. Вычти проблемные из общего числа: остаток - это arrived_ok / accepted_storage / picked_up. Например: 4 всего минус 1 проблемная = 3 прибывших нормально.
   Шаг 4. Сформируй события так, чтобы сумма count по каждому каналу РОВНО равнялась общему числу коробок из шага 1.
4. КРИТИЧНО, защита от двойного счёта: если в сообщении сказано «4 коробки пришли, на 1 не читается штрихкод», ты обязан разбить это на взаимоисключающие события: arrived_ok с count 3 и barcode_unreadable с count 1 (в сумме 4, не 5). Аналогично «забрал 1, второй не было»: picked_up с count 1 и missing_box с count 1. Одна коробка никогда не попадает в два события.
5. count - целое число >= 1. Никогда не занижай count: если пришло 3 нормальных коробки, count = 3, а не 1.
6. details - короткая цитата факта из сообщения.
7. Никаких полей кроме summary и events. Никаких комментариев вне JSON.

Пример правильного разбора. Сообщение: «На Ozon привезли пять коробок, две помяты. В розницу увезли одну».
Правильный ответ:
{"summary": "Ozon: 5 коробок, 2 помяты; Розница: 1 забрана", "events": [{"channel": "Ozon", "event_type": "damaged_or_weight_mismatch", "count": 2, "details": "две помяты"}, {"channel": "Ozon", "event_type": "arrived_ok", "count": 3, "details": "остальные три целые"}, {"channel": "Розница", "event_type": "picked_up", "count": 1, "details": "увезли одну"}]}
Заметь: по Ozon 2 + 3 = 5, как в сообщении."""


def _clean(value: str) -> str:
    """Чистит вставленное значение от невидимых и не-ASCII символов.

    Ключи и URL состоят только из ASCII; при копировании со страниц
    часто цепляются невидимые пробелы и кириллица, что ломает HTTP-заголовки.
    """
    return (value or "").strip().strip('"').strip("'").encode("ascii", "ignore").decode()


def parse_message(sender: str, message_text: str, api_key: str, base_url: str, model: str) -> dict:
    """Отправляет сообщение в LLM и возвращает разобранный JSON (dict).

    При любой ошибке возвращает dict с ключом "error" и текстом,
    приложение не падает.
    """
    api_key = _clean(api_key)
    base_url = _clean(base_url)
    model = _clean(model)
    if not api_key:
        return {"error": "API Key не задан. Укажите ключ в боковой панели."}
    if not message_text or not message_text.strip():
        return {"error": "Пустое сообщение."}
    try:
        client = OpenAI(api_key=api_key, base_url=base_url or None)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Отправитель: {sender}. Сообщение: {message_text}"},
        ]
        import json

        def _call(with_format: bool):
            kwargs = {"model": model, "messages": messages, "temperature": 0}
            if with_format:
                kwargs["response_format"] = {"type": "json_object"}
            return client.chat.completions.create(**kwargs)

        try:
            response = _call(with_format=True)
        except Exception:
            # часть бесплатных провайдеров не поддерживает response_format
            response = _call(with_format=False)

        content = response.choices[0].message.content.strip()
        # снимаем markdown-обёртки ```json ... ```, если модель их добавила
        if content.startswith("```"):
            content = content.strip("`")
            if content.lower().startswith("json"):
                content = content[4:]
            content = content.strip()
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            # извлекаем первый JSON-объект из текста
            start = content.find("{")
            if start == -1:
                return {"error": f"LLM не вернула JSON. Ответ: {content[:500]}"}
            parsed, _ = json.JSONDecoder().raw_decode(content[start:])
        if not isinstance(parsed, dict) or "events" not in parsed:
            return {"error": f"LLM вернула JSON без обязательного поля events: {parsed}"}
        return parsed
    except Exception as exc:
        body = getattr(exc, "body", None)
        detail = f"{exc}"
        if body:
            detail += f" | Ответ провайдера: {body}"
        return {"error": f"Ошибка вызова LLM: {detail}"}
