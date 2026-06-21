#!/usr/bin/env python3
"""Kaiten MCP server.

Предоставляет LLM-агенту инструменты для работы с Kaiten через REST API
(https://developers.kaiten.ru). Транспорт — stdio.

Конфигурация через переменные окружения:
    KAITEN_DOMAIN     — поддомен компании, напр. "mycompany" (для mycompany.kaiten.ru)
                        ИЛИ
    KAITEN_BASE_URL   — полный базовый URL, напр. "https://mycompany.kaiten.ru/api/v1"
    KAITEN_API_TOKEN  — bearer-токен (https://<домен>.kaiten.ru/profile/api-key)
    KAITEN_API_VERSION — "v1" (по умолчанию) или "latest"; игнорируется если задан KAITEN_BASE_URL
    KAITEN_TIMEOUT    — таймаут запроса в секундах (по умолчанию 30)
"""

from __future__ import annotations

import os
import asyncio
import time
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP

# --------------------------------------------------------------------------- #
# Конфигурация
# --------------------------------------------------------------------------- #

def _build_base_url() -> str:
    base = os.environ.get("KAITEN_BASE_URL", "").strip().rstrip("/")
    if base:
        return base
    domain = os.environ.get("KAITEN_DOMAIN", "").strip()
    if not domain:
        raise RuntimeError(
            "Не задан ни KAITEN_BASE_URL, ни KAITEN_DOMAIN. "
            "Укажите поддомен компании в KAITEN_DOMAIN (напр. 'mycompany')."
        )
    version = os.environ.get("KAITEN_API_VERSION", "v1").strip() or "v1"
    return f"https://{domain}.kaiten.ru/api/{version}"


BASE_URL = _build_base_url()
TOKEN = os.environ.get("KAITEN_API_TOKEN", "").strip()
TIMEOUT = float(os.environ.get("KAITEN_TIMEOUT", "30"))
# Веб-база для построения ссылок на карточки (без /api/...).
WEB_BASE = BASE_URL.split("/api/")[0]

MAX_RETRIES_ON_429 = 4

mcp = FastMCP("kaiten")

_client: Optional[httpx.AsyncClient] = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        if not TOKEN:
            raise RuntimeError(
                "Не задан KAITEN_API_TOKEN. Получите токен на "
                "https://<домен>.kaiten.ru/profile/api-key"
            )
        _client = httpx.AsyncClient(
            base_url=BASE_URL,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=TIMEOUT,
        )
    return _client


# --------------------------------------------------------------------------- #
# Низкоуровневый HTTP-помощник
# --------------------------------------------------------------------------- #

async def _request(
    method: str,
    path: str,
    *,
    params: Optional[dict[str, Any]] = None,
    json: Optional[dict[str, Any]] = None,
) -> Any:
    """Выполняет запрос к Kaiten API с обработкой 429 и понятными ошибками."""
    client = _get_client()
    clean_params = {k: v for k, v in (params or {}).items() if v is not None}
    clean_json = {k: v for k, v in (json or {}).items() if v is not None} if json is not None else None

    last_exc: Optional[Exception] = None
    for attempt in range(MAX_RETRIES_ON_429 + 1):
        try:
            resp = await client.request(method, path, params=clean_params or None, json=clean_json)
        except httpx.RequestError as exc:  # сетевые ошибки
            raise RuntimeError(f"Сетевая ошибка при обращении к Kaiten ({method} {path}): {exc}") from exc

        if resp.status_code == 429 and attempt < MAX_RETRIES_ON_429:
            reset = resp.headers.get("X-RateLimit-Reset")
            wait = 1.0
            if reset:
                try:
                    wait = max(0.5, float(reset) - time.time())
                except ValueError:
                    wait = 1.0
            await asyncio.sleep(min(wait, 10.0))
            continue

        if resp.is_success:
            if resp.status_code == 204 or not resp.content:
                return {"ok": True, "status": resp.status_code}
            try:
                return resp.json()
            except ValueError:
                return {"ok": True, "status": resp.status_code, "raw": resp.text}

        # Ошибка — формируем читаемое сообщение
        body = resp.text[:1000]
        hints = {
            400: "проверьте тело запроса/обязательные поля",
            401: "недействительный токен (KAITEN_API_TOKEN)",
            403: "недостаточно прав для этой операции",
            404: "объект не найден (проверьте id)",
            429: "превышен лимит запросов",
        }
        hint = hints.get(resp.status_code, "")
        msg = f"Kaiten API {resp.status_code} на {method} {path}"
        if hint:
            msg += f" — {hint}"
        if body:
            msg += f". Ответ: {body}"
        last_exc = RuntimeError(msg)
        break

    raise last_exc or RuntimeError(f"Неизвестная ошибка при {method} {path}")


# --------------------------------------------------------------------------- #
# Утилиты форматирования
# --------------------------------------------------------------------------- #

_STATE_NAMES = {1: "queued", 2: "in_progress", 3: "done"}


def _card_url(card_id: Any) -> str:
    return f"{WEB_BASE}/{card_id}"


def _summarize_card(card: dict[str, Any]) -> dict[str, Any]:
    """Компактное представление карточки для списков (экономит контекст)."""
    if not isinstance(card, dict):
        return card
    owner = card.get("owner") or {}
    out = {
        "id": card.get("id"),
        "title": card.get("title"),
        "state": _STATE_NAMES.get(card.get("state"), card.get("state")),
        "condition": "archived" if card.get("condition") == 2 else "live",
        "archived": card.get("archived"),
        "board_id": card.get("board_id"),
        "column_id": card.get("column_id"),
        "lane_id": card.get("lane_id"),
        "type_id": card.get("type_id"),
        "owner_id": card.get("owner_id"),
        "owner": owner.get("full_name") or owner.get("email"),
        "due_date": card.get("due_date"),
        "asap": card.get("asap"),
        "size_text": card.get("size_text"),
        "comments_total": card.get("comments_total"),
        "url": _card_url(card.get("id")),
    }
    if card.get("description") is not None:
        desc = str(card["description"])
        out["description"] = desc if len(desc) <= 500 else desc[:500] + "…"
    return {k: v for k, v in out.items() if v is not None}


# --------------------------------------------------------------------------- #
# Discovery / справочники
# --------------------------------------------------------------------------- #

@mcp.tool(annotations={"title": "Текущий пользователь", "readOnlyHint": True})
async def kaiten_whoami() -> dict[str, Any]:
    """Возвращает данные текущего пользователя (владельца токена): id, имя, email.
    Полезно как проверка соединения и для подстановки owner_id/responsible_id."""
    return await _request("GET", "/users/current")


@mcp.tool(annotations={"title": "Список пространств", "readOnlyHint": True})
async def kaiten_list_spaces() -> list[dict[str, Any]]:
    """Возвращает список пространств (spaces) компании: id, title."""
    data = await _request("GET", "/spaces")
    if isinstance(data, list):
        return [{"id": s.get("id"), "title": s.get("title"), "archived": s.get("archived")} for s in data]
    return data


@mcp.tool(annotations={"title": "Доски пространства", "readOnlyHint": True})
async def kaiten_list_boards(space_id: int) -> list[dict[str, Any]]:
    """Возвращает список досок (boards) внутри пространства space_id: id, title."""
    data = await _request("GET", f"/spaces/{space_id}/boards")
    if isinstance(data, list):
        return [{"id": b.get("id"), "title": b.get("title")} for b in data]
    return data


@mcp.tool(annotations={"title": "Структура доски", "readOnlyHint": True})
async def kaiten_get_board(board_id: int) -> dict[str, Any]:
    """Возвращает доску board_id вместе с колонками (columns) и дорожками (lanes).
    Используйте этот инструмент, чтобы узнать column_id и lane_id перед созданием
    или перемещением карточек."""
    board = await _request("GET", f"/boards/{board_id}")
    columns = board.get("columns") or []
    lanes = board.get("lanes") or []
    return {
        "id": board.get("id"),
        "title": board.get("title"),
        "columns": [
            {"id": c.get("id"), "title": c.get("title"), "type": c.get("type"), "sort_order": c.get("sort_order")}
            for c in columns
        ],
        "lanes": [{"id": l.get("id"), "title": l.get("title"), "sort_order": l.get("sort_order")} for l in lanes],
    }


@mcp.tool(annotations={"title": "Список пользователей", "readOnlyHint": True})
async def kaiten_list_users(query: Optional[str] = None, limit: int = 100) -> list[dict[str, Any]]:
    """Возвращает пользователей компании (id, full_name, email, username).
    query — необязательный текстовый фильтр по имени/почте (фильтруется на стороне клиента)."""
    data = await _request("GET", "/users")
    if not isinstance(data, list):
        return data
    users = [
        {"id": u.get("id"), "full_name": u.get("full_name"), "email": u.get("email"), "username": u.get("username")}
        for u in data
    ]
    if query:
        q = query.lower()
        users = [u for u in users if q in (str(u.get("full_name", "")) + str(u.get("email", "")) + str(u.get("username", ""))).lower()]
    return users[:limit]


@mcp.tool(annotations={"title": "Типы карточек", "readOnlyHint": True})
async def kaiten_list_card_types() -> list[dict[str, Any]]:
    """Возвращает типы карточек компании (id, name, letter, color) для поля type_id."""
    data = await _request("GET", "/card-types")
    if isinstance(data, list):
        return [{"id": t.get("id"), "name": t.get("name"), "letter": t.get("letter"), "color": t.get("color")} for t in data]
    return data


# --------------------------------------------------------------------------- #
# Карточки: чтение
# --------------------------------------------------------------------------- #

@mcp.tool(annotations={"title": "Поиск карточек", "readOnlyHint": True})
async def kaiten_search_cards(
    query: Optional[str] = None,
    space_id: Optional[int] = None,
    board_id: Optional[int] = None,
    column_id: Optional[int] = None,
    lane_id: Optional[int] = None,
    type_id: Optional[int] = None,
    owner_id: Optional[int] = None,
    responsible_id: Optional[int] = None,
    member_ids: Optional[str] = None,
    tag: Optional[str] = None,
    states: Optional[str] = None,
    condition: Optional[int] = None,
    archived: Optional[bool] = None,
    asap: Optional[bool] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
    updated_after: Optional[str] = None,
    updated_before: Optional[str] = None,
    due_date_after: Optional[str] = None,
    due_date_before: Optional[str] = None,
    with_description: bool = False,
    order_by: Optional[str] = None,
    order_direction: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Ищет карточки с фильтрами. Возвращает компактные сводки (для полей карточки
    используйте kaiten_get_card).

    Ключевые фильтры:
      query           — полнотекстовый поиск по содержимому карточки
      space_id/board_id/column_id/lane_id — ограничение областью
      type_id, owner_id, responsible_id   — по типу/владельцу/ответственному
      member_ids      — id участников через запятую ("12,15")
      tag             — фильтр по тегу
      states          — состояния через запятую: 1=queued, 2=in_progress, 3=done
      condition       — 1 = на доске, 2 = в архиве
      archived/asap   — булевы флаги
      *_after/*_before — даты в ISO 8601 (created/updated/due_date)
      with_description — если True, добавляет текст описания в каждую сводку
      order_by/order_direction — сортировка ("asc"/"desc")
      limit (макс. 100), offset — пагинация.

    Подсказка: при пустом результате расширьте фильтры или уберите condition/archived.
    """
    params: dict[str, Any] = {
        "query": query,
        "space_id": space_id,
        "board_id": board_id,
        "column_id": column_id,
        "lane_id": lane_id,
        "type_id": type_id,
        "owner_id": owner_id,
        "responsible_id": responsible_id,
        "member_ids": member_ids,
        "tag": tag,
        "states": states,
        "condition": condition,
        "archived": archived,
        "asap": asap,
        "created_after": created_after,
        "created_before": created_before,
        "updated_after": updated_after,
        "updated_before": updated_before,
        "due_date_after": due_date_after,
        "due_date_before": due_date_before,
        "order_by": order_by,
        "order_direction": order_direction,
        "limit": min(max(int(limit), 1), 100),
        "offset": max(int(offset), 0),
    }
    if with_description:
        params["additional_card_fields"] = "description"

    data = await _request("GET", "/cards", params=params)
    cards = data if isinstance(data, list) else data.get("cards", data)
    summaries = [_summarize_card(c) for c in cards] if isinstance(cards, list) else cards
    count = len(summaries) if isinstance(summaries, list) else None
    return {
        "count": count,
        "offset": params["offset"],
        "limit": params["limit"],
        "next_offset": params["offset"] + count if count == params["limit"] else None,
        "cards": summaries,
    }


@mcp.tool(annotations={"title": "Карточка целиком", "readOnlyHint": True})
async def kaiten_get_card(card_id: int) -> dict[str, Any]:
    """Возвращает полную карточку по id: описание, члены, чеклисты, теги, свойства и т.д.
    Добавляет поле url со ссылкой на карточку."""
    card = await _request("GET", f"/cards/{card_id}")
    if isinstance(card, dict):
        card["url"] = _card_url(card.get("id", card_id))
    return card


@mcp.tool(annotations={"title": "Комментарии карточки", "readOnlyHint": True})
async def kaiten_list_comments(card_id: int) -> list[dict[str, Any]]:
    """Возвращает комментарии карточки card_id (id, текст, автор, дата)."""
    data = await _request("GET", f"/cards/{card_id}/comments")
    if isinstance(data, list):
        out = []
        for c in data:
            author = c.get("author") or {}
            out.append({
                "id": c.get("id"),
                "text": c.get("text"),
                "author": author.get("full_name") or author.get("email"),
                "created": c.get("created"),
            })
        return out
    return data


# --------------------------------------------------------------------------- #
# Карточки: запись
# --------------------------------------------------------------------------- #

@mcp.tool(annotations={"title": "Создать карточку"})
async def kaiten_create_card(
    title: str,
    board_id: int,
    column_id: Optional[int] = None,
    lane_id: Optional[int] = None,
    type_id: Optional[int] = None,
    owner_id: Optional[int] = None,
    responsible_id: Optional[int] = None,
    description: Optional[str] = None,
    due_date: Optional[str] = None,
    asap: Optional[bool] = None,
    size_text: Optional[str] = None,
    position: Optional[int] = None,
) -> dict[str, Any]:
    """Создаёт карточку. Обязательны title и board_id.
    column_id/lane_id определяют ячейку (узнать через kaiten_get_board).
    description по умолчанию трактуется как markdown.
    due_date — дедлайн в ISO 8601. position: 1 = в начало ячейки, 2 = в конец.
    Возвращает созданную карточку со ссылкой url."""
    body = {
        "title": title,
        "board_id": board_id,
        "column_id": column_id,
        "lane_id": lane_id,
        "type_id": type_id,
        "owner_id": owner_id,
        "responsible_id": responsible_id,
        "description": description,
        "due_date": due_date,
        "asap": asap,
        "size_text": size_text,
        "position": position,
    }
    card = await _request("POST", "/cards", json=body)
    if isinstance(card, dict):
        card["url"] = _card_url(card.get("id"))
    return card


@mcp.tool(annotations={"title": "Обновить карточку", "idempotentHint": True})
async def kaiten_update_card(
    card_id: int,
    title: Optional[str] = None,
    description: Optional[str] = None,
    column_id: Optional[int] = None,
    lane_id: Optional[int] = None,
    board_id: Optional[int] = None,
    type_id: Optional[int] = None,
    owner_id: Optional[int] = None,
    responsible_id: Optional[int] = None,
    due_date: Optional[str] = None,
    asap: Optional[bool] = None,
    size_text: Optional[str] = None,
) -> dict[str, Any]:
    """Обновляет переданные поля карточки card_id (остальные не трогаются).
    Для перемещения по доске удобнее kaiten_move_card.
    due_date=null очистить нельзя через этот инструмент (передавайте строку ISO 8601)."""
    body = {
        "title": title,
        "description": description,
        "column_id": column_id,
        "lane_id": lane_id,
        "board_id": board_id,
        "type_id": type_id,
        "owner_id": owner_id,
        "responsible_id": responsible_id,
        "due_date": due_date,
        "asap": asap,
        "size_text": size_text,
    }
    if all(v is None for k, v in body.items()):
        raise RuntimeError("Не передано ни одного поля для обновления.")
    card = await _request("PATCH", f"/cards/{card_id}", json=body)
    if isinstance(card, dict):
        card["url"] = _card_url(card.get("id", card_id))
    return _summarize_card(card) if isinstance(card, dict) else card


@mcp.tool(annotations={"title": "Переместить карточку", "idempotentHint": True})
async def kaiten_move_card(
    card_id: int,
    column_id: Optional[int] = None,
    lane_id: Optional[int] = None,
    board_id: Optional[int] = None,
) -> dict[str, Any]:
    """Перемещает карточку в другую колонку/дорожку/доску.
    Укажите хотя бы один из column_id, lane_id, board_id (узнать через kaiten_get_board)."""
    if column_id is None and lane_id is None and board_id is None:
        raise RuntimeError("Укажите column_id, lane_id или board_id для перемещения.")
    body = {"column_id": column_id, "lane_id": lane_id, "board_id": board_id}
    card = await _request("PATCH", f"/cards/{card_id}", json=body)
    return _summarize_card(card) if isinstance(card, dict) else card


@mcp.tool(annotations={"title": "Архивировать/восстановить карточку", "idempotentHint": True})
async def kaiten_archive_card(card_id: int, archive: bool = True) -> dict[str, Any]:
    """Архивирует карточку (archive=True) или восстанавливает на доску (archive=False).
    Реализовано через condition: 2 = архив, 1 = на доске."""
    body = {"condition": 2 if archive else 1}
    card = await _request("PATCH", f"/cards/{card_id}", json=body)
    return _summarize_card(card) if isinstance(card, dict) else card


@mcp.tool(annotations={"title": "Удалить карточку", "destructiveHint": True})
async def kaiten_delete_card(card_id: int) -> dict[str, Any]:
    """БЕЗВОЗВРАТНО удаляет карточку card_id. В большинстве случаев предпочтительнее
    архивирование (kaiten_archive_card). Используйте только при явном запросе."""
    return await _request("DELETE", f"/cards/{card_id}")


# --------------------------------------------------------------------------- #
# Комментарии, чеклисты, участники, теги, время
# --------------------------------------------------------------------------- #

@mcp.tool(annotations={"title": "Добавить комментарий"})
async def kaiten_add_comment(card_id: int, text: str) -> dict[str, Any]:
    """Добавляет комментарий (text, markdown) к карточке card_id."""
    return await _request("POST", f"/cards/{card_id}/comments", json={"text": text})


@mcp.tool(annotations={"title": "Добавить чеклист"})
async def kaiten_add_checklist(card_id: int, name: str) -> dict[str, Any]:
    """Создаёт чеклист с названием name на карточке card_id.
    Возвращает чеклист с его id (для добавления пунктов)."""
    return await _request("POST", f"/cards/{card_id}/checklists", json={"name": name})


@mcp.tool(annotations={"title": "Добавить пункт чеклиста"})
async def kaiten_add_checklist_item(card_id: int, checklist_id: int, text: str) -> dict[str, Any]:
    """Добавляет пункт text в чеклист checklist_id карточки card_id."""
    return await _request(
        "POST", f"/cards/{card_id}/checklists/{checklist_id}/items", json={"text": text}
    )


@mcp.tool(annotations={"title": "Обновить пункт чеклиста", "idempotentHint": True})
async def kaiten_update_checklist_item(
    card_id: int,
    checklist_id: int,
    item_id: int,
    checked: Optional[bool] = None,
    text: Optional[str] = None,
) -> dict[str, Any]:
    """Обновляет пункт item_id чеклиста: отмечает выполнение (checked) и/или меняет текст."""
    if checked is None and text is None:
        raise RuntimeError("Передайте checked и/или text.")
    return await _request(
        "PATCH",
        f"/cards/{card_id}/checklists/{checklist_id}/items/{item_id}",
        json={"checked": checked, "text": text},
    )


@mcp.tool(annotations={"title": "Добавить участника"})
async def kaiten_add_member(card_id: int, user_id: int) -> dict[str, Any]:
    """Добавляет пользователя user_id участником карточки card_id."""
    return await _request("POST", f"/cards/{card_id}/members", json={"user_id": user_id})


@mcp.tool(annotations={"title": "Убрать участника", "destructiveHint": True})
async def kaiten_remove_member(card_id: int, user_id: int) -> dict[str, Any]:
    """Удаляет пользователя user_id из участников карточки card_id."""
    return await _request("DELETE", f"/cards/{card_id}/members/{user_id}")


@mcp.tool(annotations={"title": "Добавить тег"})
async def kaiten_add_tag(card_id: int, name: str) -> dict[str, Any]:
    """Добавляет тег name к карточке card_id (создаётся, если не существует)."""
    return await _request("POST", f"/cards/{card_id}/tags", json={"name": name})


@mcp.tool(annotations={"title": "Списать время"})
async def kaiten_add_time_log(
    card_id: int,
    time_spent: int,
    for_date: str,
    role_id: int = -1,
    comment: Optional[str] = None,
) -> dict[str, Any]:
    """Списывает время на карточку card_id. В Kaiten API time_spent, for_date и role_id обязательны.
    time_spent — затраченное время в МИНУТАХ (минимум 1).
    for_date — дата записи в формате YYYY-MM-DD (напр. "2026-06-21"), НЕ полный ISO 8601.
    role_id — id роли; по умолчанию -1 (предопределённая роль «Сотрудник»/Employee).
    comment — необязательный комментарий к списанию (до 4096 символов)."""
    body = {"time_spent": time_spent, "for_date": for_date, "role_id": role_id, "comment": comment}
    return await _request("POST", f"/cards/{card_id}/time-logs", json=body)


# --------------------------------------------------------------------------- #
# Точка входа
# --------------------------------------------------------------------------- #

if __name__ == "__main__":
    mcp.run()
