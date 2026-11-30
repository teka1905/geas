"""Тонкий адаптер над публичным API JJ.

Вся работа с JJ сосредоточена здесь. Это сделано намеренно: если однажды
понадобится приватное API JJ, оно окажется ровно в одном version-checked месте,
а не размажется по всей библиотеке.

На проверенном диапазоне ``jj>=2.9,<3`` приватное API **не требуется**. Всё, что
нужно, публично: :func:`jj.match`, :class:`jj.Response`, :func:`jj.mock.mocked`,
а у ``Mocked`` — свойства ``history``, методы ``fetch_history()`` и
``wait_for_requests()``. У элемента истории публичны ``method``, ``path``,
``segments``, ``params``, ``headers``, ``body`` и ``raw``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ...errors import ContractMockError, MissingExtraError

if TYPE_CHECKING:
    from jj.matchers import ResolvableMatcher

__all__ = [
    "SUPPORTED_JJ",
    "build_matcher",
    "build_response",
    "check_version",
    "create_mocked",
    "history_request_parts",
]

#: Проверенный диапазон версий JJ.
SUPPORTED_JJ = ((2, 9), (3, 0))


def _import_jj() -> Any:
    try:
        import jj
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise MissingExtraError("jj", "operation-aware моки") from exc
    return jj


def _parse_version(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in raw.split("."):
        digits = ""
        for char in chunk:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def check_version() -> str:
    """Убедиться, что установленная версия JJ входит в проверенный диапазон."""
    jj = _import_jj()
    raw = str(getattr(jj, "version", "0"))
    version = _parse_version(raw)
    low, high = SUPPORTED_JJ
    if not version or not (low <= version[: len(low)] < high):
        raise ContractMockError(
            f"установлен jj {raw}, а библиотека проверена на "
            f">={'.'.join(map(str, low))},<{'.'.join(map(str, high))}. "
            f"Обновите jj или зафиксируйте совместимую версию"
        )
    return raw


def build_matcher(
    *,
    method: str,
    path: str | Sequence[str],
    params: Mapping[str, Any] | None = None,
    headers: Mapping[str, Any] | None = None,
    matcher: ResolvableMatcher | None = None,
) -> Any:
    """Собрать matcher запроса.

    ``path`` может содержать шаблонные сегменты ``{name}``: JJ разбирает их сам и
    отдаёт значения в ``segments`` элемента истории. Несколько путей — это
    альтернативные формы одного маршрута: запрос подходит, если совпала любая.
    """
    jj = _import_jj()
    paths = [path] if isinstance(path, str) else list(path)
    constraints = jj.match(
        method=method,
        params={key: str(value) for key, value in (params or {}).items()} or None,
        headers={key: str(value) for key, value in (headers or {}).items()} or None,
    )
    routes = [jj.match_path(item) for item in paths]
    route = routes[0] if len(routes) == 1 else jj.match_any(routes)
    checks = [constraints, route]
    if matcher is not None:
        from jj.matchers import regex

        # При успехе восстанавливаем сегменты операции. При отказе PathMatcher
        # очищает segments для следующего обработчика JJ. Регулярное выражение
        # (?!) не совпадает ни с одним путём, поэтому эта ветка всегда даёт False.
        capture_operation_segments = jj.match_all([matcher, route])
        clear_segments_on_miss = jj.match_path(regex(r"(?!)"))
        checks.append(jj.match_any([capture_operation_segments, clear_segments_on_miss]))
    return jj.match_all(checks)


def build_response(
    *,
    status: int,
    body: Any,
    has_body: bool,
    as_text: bool = False,
    headers: Mapping[str, str] | None = None,
) -> Any:
    """Собрать ответ мока.

    Для варианта без тела (например 204) ``json`` не передаётся вовсе: иначе JJ
    отдал бы литерал ``null``, которого в контракте нет.

    ``as_text`` отдаёт строку как есть, а не JSON-литералом в кавычках: так устроено
    тело ``text/*``. Кодировка берётся из ``Content-Type``, а если ``charset`` там
    не указан, JJ дописывает ``charset=utf-8``.
    """
    jj = _import_jj()
    if has_body and as_text:
        return jj.Response(status=status, text=body, headers=dict(headers or {}))
    if has_body:
        return jj.Response(status=status, json=body, headers=dict(headers or {}))
    return jj.Response(status=status, headers=dict(headers or {}))


def create_mocked(matcher: Any, response: Any) -> Any:
    """Создать ``jj.Mocked``.

    ``disposable=True`` задаётся явно, потому что по умолчанию JJ читает его из
    переменной окружения: v0.1 не поддерживает persistent-моки и не должен зависеть
    от настроек машины.
    """
    from jj.mock import mocked

    return mocked(matcher, response, disposable=True, prefetch_history=True)


def history_request_parts(item: Any) -> dict[str, Any]:
    """Разобрать элемент истории JJ в диалектно-нейтральные части.

    Элемент истории — это ``TypedDict`` с ключами ``request``/``response``.
    Работаем только с публичными свойствами запроса.
    """
    request = item["request"] if isinstance(item, dict) else item.request
    return {
        "method": request.method,
        "path": request.path,
        "segments": dict(request.segments or {}),
        "params": _pairs(request.params),
        "headers": _pairs(request.headers),
        "body": request.body,
        "raw": getattr(request, "raw", None),
    }


def _pairs(multi: Any) -> list[tuple[str, str]]:
    if multi is None:
        return []
    if hasattr(multi, "items"):
        return [(str(key), str(value)) for key, value in multi.items()]
    return [(str(key), str(value)) for key, value in multi]


def _unused(_: Sequence[Any]) -> None:  # pragma: no cover
    """Служебная заглушка, чтобы typing-импорты не считались лишними."""
