"""Валидация по JSON Schema и разбор сериализованных параметров.

Это **независимый от d42** путь проверки. Он работает всегда — и когда extra
``[d42]`` не установлен, и рядом с d42-проверкой. Именно он держит точную
семантику ``oneOf``, ``discriminator``, ``format`` и границ.

Сеть не используется: валидатор получает пустой :class:`referencing.Registry`,
чей ``retrieve`` всегда бросает исключение. Любая попытка внешнего разрешения
``$ref`` превращается в ошибку контракта, а не в HTTP-запрос.
"""

from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable

from ..errors import RefResolutionError, RequestContractError, ValidationFailedError
from ..models import Direction, ParameterLocation

__all__ = [
    "ARRAY_DELIMITERS",
    "MAX_VALUE_REPR",
    "decode_parameter",
    "decode_scalar",
    "encode_scalar",
    "json_schema_validator",
    "json_type",
    "safe_repr",
    "validate_instance",
    "wire_text",
]

#: Разделители для массивов, сериализованных одной строкой.
ARRAY_DELIMITERS: dict[str, str] = {
    "form": ",",
    "simple": ",",
    "spaceDelimited": " ",
    "pipeDelimited": "|",
}

#: Длина безопасного представления фактического значения в тексте ошибки.
MAX_VALUE_REPR = 200

_INTEGER = re.compile(r"^-?\d+$")
_NUMBER = re.compile(r"^-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_URL_FORBIDDEN = re.compile(r"[^\x21-\x7e]")

# Сохраняем именно checker'ы Draft 2020-12 (у других диалектов правила могут
# отличаться), но регистрируем расширения только в собственном экземпляре.
_FORMAT_CHECKER = FormatChecker(formats=())
_FORMAT_CHECKER.checkers.update(Draft202012Validator.FORMAT_CHECKER.checkers)


@_FORMAT_CHECKER.checks("url", raises=ValueError)
def _is_url(instance: object) -> bool:
    """Абсолютный ASCII URI с authority и непустым host, кроме mailto и urn.

    Path, query, fragment, IPv4, IPv6 и punycode разрешены. Порт, если указан,
    должен состоять из ASCII-цифр и лежать в 0..65535; пустой порт запрещён.
    Проверка синтаксическая: DNS и сетевые обращения не используются.
    """
    if not isinstance(instance, str):
        return True
    # urlsplit удаляет некоторые управляющие символы, а URI-checker может
    # принять завершающий LF. Проверяем исходную строку до обоих разборов.
    if _URL_FORBIDDEN.search(instance):
        return False
    # В RFC 3986 §3.2.2 флаг IPvFuture регистронезависим, но оба парсера
    # ожидают строчную v. Литерал '[' допустим только в начале IP-адреса.
    uri = instance.replace("[V", "[v", 1)
    if not _FORMAT_CHECKER.conforms(uri, "uri"):
        return False
    parts = urlsplit(uri)
    if not parts.scheme or parts.scheme in {"mailto", "urn"} or not parts.hostname:
        return False
    authority = parts.netloc.rsplit("@", 1)[-1]
    if authority.endswith("]") or ":" not in authority:
        return True
    # Синтаксис URI уже гарантирует ASCII-цифры. Не используем .port/int():
    # число ведущих нулей не должно упираться в лимит Python на длину int.
    port = authority.rsplit(":", 1)[1]
    if not port:
        return False
    significant_port = port.lstrip("0")
    return len(significant_port) < 5 or (len(significant_port) == 5 and significant_port <= "65535")


def _no_network(uri: str) -> Any:
    raise RefResolutionError(
        f"схема пытается разрешить внешний ресурс {uri!r}. Библиотека никогда не ходит в сеть; "
        f"все определения обязаны лежать в $defs самого документа"
    )


# ``retrieve`` задаётся явно, хотя у ``referencing`` и дефолт бросает исключение:
# так гарантия «никогда не ходим в сеть» видна прямо здесь и не зависит от того,
# что решит библиотека в следующей версии. mypy не видит kwarg, потому что attrs
# генерирует ``__init__`` с приватным именем поля ``_retrieve``.
_EMPTY_REGISTRY: Registry[Any] = Registry(retrieve=_no_network)  # type: ignore[call-arg]


def safe_repr(value: Any) -> str:
    """``repr`` значения, усечённый до :data:`MAX_VALUE_REPR` символов для текста ошибки."""
    text = repr(value)
    if len(text) > MAX_VALUE_REPR:
        return text[: MAX_VALUE_REPR - 1] + "…"
    return text


def _pointer(parts: Any) -> str:
    tokens = [str(item).replace("~", "~0").replace("/", "~1") for item in parts]
    return "/" + "/".join(tokens) if tokens else ""


def json_schema_validator(
    schema: dict[str, Any], *, check_formats: bool = True
) -> Draft202012Validator:
    """Валидатор JSON Schema с теми же настройками, что у проверки ответов и запросов.

    Draft 2020-12 и пустой реестр ссылок: внешний ``$ref`` становится ошибкой, а
    не HTTP-запросом. ``check_formats=False`` отключает проверку ``format`` — так
    работает d42-путь, который ``format`` не проверяет и не генерирует.
    """
    return Draft202012Validator(
        schema,
        registry=_EMPTY_REGISTRY,
        format_checker=_FORMAT_CHECKER if check_formats else None,
    )


def validate_instance(
    schema: dict[str, Any],
    instance: Any,
    *,
    operation_key: str,
    direction: Direction,
    part: str,
    request_index: int | None = None,
) -> None:
    """Проверить значение по JSON Schema и превратить первую ошибку в ошибку контракта.

    Ошибка несёт operation key, направление, часть запроса, JSON Pointer внутри
    значения, указатель в схеме, нарушенное правило и безопасное представление
    фактического значения.
    """
    validator = json_schema_validator(schema)
    try:
        errors = sorted(validator.iter_errors(instance), key=lambda item: list(item.absolute_path))
    except Exception as exc:
        # ``jsonschema`` заворачивает ошибки разрешения ссылок в собственный тип,
        # и наружу вылезало бы чужое исключение вместо понятного объяснения.
        unresolvable = _find_unresolvable(exc)
        if unresolvable is None:
            raise
        raise RefResolutionError(
            f"схема ссылается на {unresolvable!r}, чего нет в её $defs. "
            f"Библиотека никогда не ходит в сеть: все определения обязаны лежать "
            f"внутри самого документа",
            operation_key=operation_key,
            direction=direction.value,
        ) from exc
    if not errors:
        return
    error = errors[0]
    _raise(
        error,
        operation_key=operation_key,
        direction=direction,
        part=part,
        request_index=request_index,
    )


def _find_unresolvable(error: BaseException) -> str | None:
    """Найти в цепочке причин ошибку неразрешимой ссылки и вернуть её URI."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, Unresolvable):
            return str(getattr(current, "ref", current))
        if isinstance(current, RefResolutionError):
            return current.base_message
        current = current.__cause__ or current.__context__
    return None


def _raise(
    error: ValidationError,
    *,
    operation_key: str,
    direction: Direction,
    part: str,
    request_index: int | None,
) -> None:
    message = f"{part}: {error.message}"
    kwargs: dict[str, Any] = {
        "operation_key": operation_key,
        "json_pointer": _pointer(error.absolute_path) or "/",
        "schema_pointer": _pointer(error.absolute_schema_path) or "/",
        "validator": str(error.validator),
        "expected": safe_repr(error.validator_value),
        "actual": safe_repr(error.instance),
    }
    if direction is Direction.REQUEST:
        raise RequestContractError(message, request_index=request_index, **kwargs)
    from ..errors import ResponseContractError

    raise ResponseContractError(message, **kwargs)


def decode_parameter(
    *,
    name: str,
    location: ParameterLocation,
    style: str,
    explode: bool,
    schema: dict[str, Any],
    values: list[str],
    operation_key: str,
    request_index: int | None = None,
) -> Any:
    """Восстановить типизированное значение параметра из его строкового вида.

    Разбор идёт строго по объявленным ``style``/``explode``. Значение, которое
    не приводится к объявленному типу, — это ошибка контракта, а не «ну ладно,
    оставим строкой».
    """
    kind, _ = json_type(schema)

    if kind == "array":
        items = schema.get("items") or {}
        if explode:
            raw_items = list(values)
        else:
            delimiter = ARRAY_DELIMITERS.get(style, ",")
            raw_items = [] if not values else values[0].split(delimiter)
            if len(values) > 1:
                raise RequestContractError(
                    f"параметр {name!r} объявлен с explode=false, но пришёл несколько раз "
                    f"({len(values)} значений)",
                    request_index=request_index,
                    operation_key=operation_key,
                    json_pointer=f"/{name}",
                    expected=f"одно значение, элементы через {ARRAY_DELIMITERS.get(style, ',')!r}",
                    actual=safe_repr(values),
                )
        return [
            _coerce(
                item,
                items,
                name=name,
                location=location,
                operation_key=operation_key,
                request_index=request_index,
                index=position,
            )
            for position, item in enumerate(raw_items)
        ]

    if len(values) > 1:
        raise RequestContractError(
            f"скалярный параметр {name!r} пришёл {len(values)} раз",
            request_index=request_index,
            operation_key=operation_key,
            json_pointer=f"/{name}",
            expected="одно значение",
            actual=safe_repr(values),
        )
    return _coerce(
        values[0],
        schema,
        name=name,
        location=location,
        operation_key=operation_key,
        request_index=request_index,
        index=None,
    )


def _coerce(
    text: str,
    schema: dict[str, Any],
    *,
    name: str,
    location: ParameterLocation,
    operation_key: str,
    request_index: int | None,
    index: int | None,
) -> Any:
    kind, nullable = json_type(schema)

    pointer = f"/{name}" if index is None else f"/{name}/{index}"

    def fail(expected: str) -> None:
        raise RequestContractError(
            f"{location.value}-параметр {name!r}: значение не приводится к типу {kind!r}",
            request_index=request_index,
            operation_key=operation_key,
            json_pointer=pointer,
            expected=expected,
            actual=safe_repr(text),
        )

    if (kind == "string" or kind is None) and nullable and text == "":
        return None
    try:
        return decode_scalar(text, kind)
    except ValueError as error:
        expected = str(error)
    fail(expected)
    raise AssertionError("unreachable")


def json_type(schema: dict[str, Any] | Any) -> tuple[Any, bool]:
    """Тип JSON Schema без ``null`` и признак, допускает ли схема ``null`` по ``type``.

    ``{"type": ["string", "null"]}`` → ``("string", True)``; без ``type`` — ``(None, False)``.
    """
    kind = schema.get("type")
    if isinstance(kind, list):
        return next((item for item in kind if item != "null"), None), "null" in kind
    return kind, False


def decode_scalar(text: str, kind: str | None) -> Any:
    """Разобрать строковый вид скаляра по типу JSON Schema.

    Правило одно на всю библиотеку: по нему проверяется перехваченный запрос,
    разбирают значение d42-схемы параметров и закреплённые ``query_params`` мока.
    Поэтому значение, которое прошло одну из этих проверок, пройдёт и остальные.

    ``kind=None`` — тип не задан: строка остаётся строкой.

    :raises ValueError: строка не приводится к типу; текст — ожидаемая форма значения.
    """
    if kind == "integer":
        if not _INTEGER.match(text):
            raise ValueError("целое число в десятичной записи")
        return int(text)
    if kind == "number":
        if not _NUMBER.match(text):
            raise ValueError("число")
        return float(text)
    if kind == "boolean":
        if text not in ("true", "false"):
            raise ValueError("'true' или 'false'")
        return text == "true"
    if kind == "string" or kind is None:
        return text
    raise ValueError(f"скалярный тип, а не {kind!r}")


def encode_scalar(value: Any) -> str:
    """Строковый вид скаляра в запросе — обратное к :func:`decode_scalar`.

    ``True`` уходит как ``"true"``, а не как ``str(True) == "True"``. Наследники
    ``str`` и ``int`` (в том числе ``Enum`` поверх них) отдают своё значение, а не
    имя члена перечисления.

    :raises ValueError: у значения нет строкового вида параметра (контейнер,
        ``None``, бесконечность или NaN).
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, int):
        return int.__repr__(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"у {value!r} нет записи числом в запросе")
        return float.__repr__(value)
    raise ValueError(f"у значения {type(value).__name__} нет строкового вида параметра")


def wire_text(value: Any) -> str:
    """Строка, которой значение закрепляется в запросе: в матчере мока и в сравнении.

    Скаляры JSON — по :func:`encode_scalar` (``True`` → ``"true"``), ``None`` — пустой
    строкой (так ``null`` записывается в запросе и так его разбирает
    :func:`decode_parameter`), прочие объекты (``UUID``, ``date``, ``Decimal``) —
    через ``str()``.

    :raises ValueError: контейнер или число без записи (бесконечность, NaN).
    """
    if value is None:
        return ""
    if isinstance(value, (bool, int, float, str)):
        return encode_scalar(value)
    if isinstance(value, (list, tuple, set, frozenset, dict, bytes, bytearray)):
        raise ValueError(f"у {type(value).__name__} нет записи одним значением параметра")
    return str(value)


def wrap_validation_error(
    error: ValidationFailedError, *, operation_key: str
) -> ValidationFailedError:
    """Дополнить ошибку ключом операции, если он ещё не проставлен."""
    if error.operation_key is None:
        error.operation_key = operation_key
    return error
