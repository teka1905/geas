"""Строгий сетевой URL: нормализация, артефакты и operation-aware runtime."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from geas.errors import RequestContractError, ResponseContractError, UnsupportedConstructError
from geas.models import ArrayNode, ObjectNode, StringNode
from geas.runtime.operation import OperationHandle
from geas.runtime.validation import json_schema_validator
from support import Project, make_project, run_isolated

URL_SCHEMA = {"type": "string", "format": "url"}
NON_NETWORK_URLS = (
    "mailto://example.com",
    "MAILTO://example.com/path?query=yes#fragment",
    "MailTo://user@example.com:80/",
    "urn://example.com",
    "URN://example.com/path?query=yes#fragment",
    "UrN://[::1]:80/",
)
VALID_URLS = (
    "https://example.com",
    "http://example.com/",
    "ftp://files.example.com/pub/file.txt",
    "wss://example.com/socket",
    "git+ssh://git@example.com:22/repo.git",
    "custom.scheme-1://host/path?key=value#fragment",
    "HTTPS://EXAMPLE.COM/path",
    "https://localhost",
    "https://does-not-exist.invalid/path",
    "http://192.0.2.1:8080/a",
    "http://[2001:db8::1]:443/path?query=yes#part",
    "http://[::1]/",
    "http://[::ffff:192.0.2.1]/",
    "test://[v1.alpha]",
    "test://[V1.alpha]",
    "test://user:pass@[VAF.alpha:beta]:00443/path?q=1#top",
    "https://xn--e1afmkfd.xn--p1ai/",
    "https://example.com:0/",
    "https://example.com:65535/",
    "https://example.com:00443/",
    "https://user:pass@example.com/a%20b?q=%23#fragment",
    "https://example.com/%D0%BF%D1%83%D1%82%D1%8C",
)
INVALID_URLS = (
    *NON_NETWORK_URLS,
    "",
    "not-a-url",
    "/relative/path",
    "../relative",
    "//example.com/path",
    "example.com/path",
    "urn:isbn:9780141036144",
    "mailto:user@example.com",
    "https:example.com",
    "https:/example.com",
    "https:///path",
    "https://",
    "https://:443/path",
    "https://user@:443/path",
    "https://user@/path",
    "file:///tmp/file",
    "1scheme://example.com",
    "https://example.com:",
    "https://example.com:/path",
    "https://example.com:abc/path",
    "https://example.com:-1/",
    "https://example.com:+80/",
    "https://example.com:65536/",
    "https://example.com:80:90/",
    "https://example.com:１２/",
    "https://[::1]:/",
    "https://[::1]:65536/",
    "https://[::1",
    "https://[not-ipv6]/",
    "test://[V.alpha]/",
    "test://[VG.alpha]/",
    "test://[V1.]/",
    "test://[V1.alpha]:65536/",
    "test://host/[V1.alpha]",
    "https://2001:db8::1/",
    "https://example.com/%",
    "https://example.com/%zz",
    "https://example.com/%0",
    "https://example.com/[bad]",
    "https://example.com/#one#two",
    "https://example.com/\\path",
    "https://exa mple.com/",
    " https://example.com",
    "https://example.com ",
    "https://example.com/a b",
    "https://example.com/?q=a b",
    "https://example.com/#a b",
    "https://пример.рф/",
    "https://example.com/путь",
    "https://example.com/\u00a0",
    "https://example.com/\u0085",
    *(f"https://example.com/{chr(code)}" for code in (*range(32), 127)),
    "ht\ttps://example.com",
    "https://exam\nple.com",
)


@pytest.mark.parametrize("value", VALID_URLS)
def test_url_accepts_absolute_network_uri(value: str) -> None:
    assert json_schema_validator(URL_SCHEMA).is_valid(value)


@pytest.mark.parametrize("value", INVALID_URLS)
def test_url_rejects_invalid_network_uri(value: str) -> None:
    errors = list(json_schema_validator(URL_SCHEMA).iter_errors(value))

    assert len(errors) == 1
    assert errors[0].validator == "format"


@pytest.mark.parametrize("value", INVALID_URLS)
def test_check_formats_false_skips_url(value: str) -> None:
    assert json_schema_validator(URL_SCHEMA, check_formats=False).is_valid(value)


@pytest.mark.parametrize("authority", ["host", "[::1]", "user:pass@host", "user:pass@[::1]"])
@pytest.mark.parametrize(
    ("port", "valid"),
    [
        ("0", True),
        ("80", True),
        ("65535", True),
        ("65536", False),
        pytest.param("9" * 5000, False, id="huge-nonzero"),
    ],
)
def test_zero_padded_port_range_is_independent_of_int_digit_limit(
    authority: str, port: str, valid: bool
) -> None:
    value = f"custom://{authority}:{'0' * 5000}{port}/path?query=yes#fragment"

    assert json_schema_validator(URL_SCHEMA).is_valid(value) is valid
    assert json_schema_validator(URL_SCHEMA, check_formats=False).is_valid(value)


@pytest.mark.parametrize("value", [None, 1, True, [], {}])
def test_url_format_leaves_non_strings_to_type_validation(value: Any) -> None:
    assert json_schema_validator({"format": "url"}).is_valid(value)
    assert not json_schema_validator(URL_SCHEMA).is_valid(value)
    assert not json_schema_validator(URL_SCHEMA, check_formats=False).is_valid(value)


@pytest.mark.parametrize(
    ("name", "valid", "invalid"),
    [
        ("uuid", "550e8400-e29b-41d4-a716-446655440000", "not-a-uuid"),
        ("date", "2024-02-29", "2023-02-29"),
        ("date-time", "2024-02-29T12:00:00Z", "2024-02-29T25:00:00Z"),
        ("email", "user@example.com", "not-an-email"),
        ("ipv4", "192.0.2.1", "999.0.0.1"),
        ("ipv6", "2001:db8::1", "2001:db8:::1"),
        ("uri", "urn:isbn:9780141036144", "/relative"),
        ("uri", "mailto:user@example.com", "https://example.com/%zz"),
        ("uri-reference", "/relative", "has a space"),
    ],
)
def test_existing_formats_and_opt_out_are_preserved(name: str, valid: str, invalid: str) -> None:
    schema = {"type": "string", "format": name}
    validator = json_schema_validator(schema)

    assert validator.is_valid(valid)
    assert not validator.is_valid(invalid)
    assert json_schema_validator(schema, check_formats=False).is_valid(invalid)


def test_url_registration_has_no_global_side_effects() -> None:
    result = run_isolated(
        """
        from jsonschema import FormatChecker

        before_class = FormatChecker.checkers.copy()
        from jsonschema import (
            Draft3Validator, Draft4Validator, Draft6Validator, Draft7Validator,
            Draft201909Validator, Draft202012Validator,
        )
        drafts = (
            Draft3Validator, Draft4Validator, Draft6Validator, Draft7Validator,
            Draft201909Validator, Draft202012Validator,
        )
        before_drafts = [draft.FORMAT_CHECKER.checkers.copy() for draft in drafts]
        existing = FormatChecker()
        before_instance = existing.checkers.copy()

        from geas.runtime.validation import json_schema_validator

        schema = {"type": "string", "format": "url"}
        assert not json_schema_validator(schema).is_valid("not-a-url")
        assert FormatChecker.checkers == before_class
        assert existing.checkers == before_instance
        assert FormatChecker().checkers == before_class
        for draft, before in zip(drafts, before_drafts):
            assert draft.FORMAT_CHECKER.checkers == before
        local = json_schema_validator(schema).format_checker
        assert local is not Draft202012Validator.FORMAT_CHECKER
        assert {k: v for k, v in local.checkers.items() if k != "url"} == before_drafts[-1]
        """
    )
    assert result.returncode == 0, result.stderr


_SPEC = """\
openapi: '3.0.3'
info: {title: URL contract, version: '1'}
paths:
  /links:
    post:
      operationId: saveLinks
      parameters:
        - name: target
          in: query
          schema: {type: string, format: url}
      requestBody:
        required: true
        content:
          application/json:
            schema: &body
              type: object
              required: [items]
              properties:
                items:
                  type: array
                  items:
                    type: object
                    required: ['link/~']
                    properties:
                      'link/~': {type: string, format: url}
      responses:
        '200':
          description: ok
          content:
            application/json:
              schema: *body
"""


@pytest.fixture(scope="module")
def url_project(tmp_path_factory: pytest.TempPathFactory) -> Project:
    project = make_project(tmp_path_factory.mktemp("url-contracts"), package="url_contracts")
    project.write_spec("api/spec.yaml", _SPEC)
    project.write_manifest(
        sources={"main": {"path": "api/spec.yaml", "selection": "explicit"}},
        operations={"api.saveLinks": {"source": "main", "operation_id": "saveLinks"}},
        policies={"unknown_formats": "reject"},
    )
    project.update()
    return project


@pytest.fixture
def url_operation(url_project: Project) -> Iterator[OperationHandle]:
    with url_project.importable() as generated:
        yield generated.operations.api.save_links


def test_normalization_and_generated_json_schema_preserve_url(url_project: Project) -> None:
    built = url_project.build().by_key("api.saveLinks")
    for body in (built.contract.request.bodies[0].schema, built.contract.responses[0].body):
        assert isinstance(body, ObjectNode)
        items = body.properties[0].schema
        assert isinstance(items, ArrayNode)
        assert isinstance(items.items, ObjectNode)
        link = items.items.properties[0].schema
        assert isinstance(link, StringNode)
        assert link.format == "url"

    parameter = built.contract.request.parameters()[0].schema
    assert isinstance(parameter, StringNode)
    assert parameter.format == "url"
    document = url_project.contract_document("api__save_links")
    for body_schema in (
        document["request"]["bodies"][0]["schema"],
        document["responses"][0]["schema"],
    ):
        assert body_schema["properties"]["items"]["items"]["properties"]["link/~"] == URL_SCHEMA
    assert document["request"]["parameters"][0]["schema"]["format"] == "url"
    url_project.check()


def test_unknown_format_policy_still_rejects(tmp_path: Path) -> None:
    project = make_project(tmp_path / "unknown")
    project.write_spec("api/spec.yaml", _SPEC.replace("format: url", "format: unknown-url"))
    project.write_manifest(sources={"main": {"path": "api/spec.yaml", "selection": "all"}})

    with pytest.raises(UnsupportedConstructError, match="format 'unknown-url' неизвестен"):
        project.build()


@pytest.mark.parametrize("value", VALID_URLS)
def test_operation_accepts_url_in_both_directions(
    url_operation: OperationHandle, value: str
) -> None:
    body = {"items": [{"link/~": value}]}
    url_operation.validate_request_body(body)
    url_operation.validate_response(body, status=200)


@pytest.mark.parametrize("direction", ["request", "response", "recorded-request"])
@pytest.mark.parametrize("value", ["https://example.com:65536", *NON_NETWORK_URLS])
def test_operation_rejects_url_with_precise_pointer(
    url_operation: OperationHandle, direction: str, value: str
) -> None:
    body = {"items": [{"link/~": value}]}
    error_type = ResponseContractError if direction == "response" else RequestContractError
    with pytest.raises(error_type) as info:
        if direction == "response":
            url_operation.validate_response(body, status=200)
        elif direction == "request":
            url_operation.validate_request_body(body)
        else:
            url_operation.validate_recorded_request(
                method="POST",
                path="/links",
                segments={},
                params=[],
                headers=[("Content-Type", "application/json")],
                body=body,
                index=7,
            )

    error = info.value
    assert error.operation_key == "api.saveLinks"
    assert error.direction == ("response" if direction == "response" else "request")
    assert error.json_pointer == "/items/0/link~1~0"
    assert error.schema_pointer == "/properties/items/items/properties/link~1~0/format"
    assert error.validator == "format"
    assert error.expected == "'url'"
    if direction == "recorded-request":
        assert error.request_index == 7


@pytest.mark.parametrize("host", ["example.com", "[::1]"])
def test_operation_accepts_port_with_many_leading_zeros(
    url_operation: OperationHandle, host: str
) -> None:
    value = f"https://{host}:{'0' * 5000}80/path"
    body = {"items": [{"link/~": value}]}

    url_operation.validate_request_body(body)
    url_operation.validate_response(body, status=200)
    url_operation.validate_recorded_request(
        method="POST",
        path="/links",
        segments={},
        params=[("target", value)],
        headers=[("Content-Type", "application/json")],
        body=body,
        index=9,
    )


def test_recorded_query_parameter_uses_url_checker(url_operation: OperationHandle) -> None:
    with pytest.raises(RequestContractError) as info:
        url_operation.validate_recorded_request(
            method="POST",
            path="/links",
            segments={},
            params=[("target", "/relative")],
            headers=[("Content-Type", "application/json")],
            body={"items": [{"link/~": VALID_URLS[0]}]},
            index=8,
        )

    assert info.value.operation_key == "api.saveLinks"
    assert info.value.json_pointer == "/"
    assert info.value.schema_pointer == "/format"
    assert info.value.validator == "format"
    assert info.value.request_index == 8


def test_url_validation_works_without_optional_extras(url_project: Project) -> None:
    result = run_isolated(
        f"""
        import sys
        sys.path.insert(0, {str(url_project.root)!r})
        from url_contracts.generated import operations
        from geas.errors import RequestContractError, ResponseContractError

        operation = operations.api.save_links
        good = {{"items": [{{"link/~": "ftp://host.invalid/path"}}]}}
        bad = {{"items": [{{"link/~": "not-a-url"}}]}}
        for validate, error_type in (
            (operation.validate_request_body, RequestContractError),
            (operation.validate_response, ResponseContractError),
        ):
            validate(good)
            try:
                validate(bad)
            except error_type as error:
                assert error.json_pointer == "/items/0/link~1~0"
                assert error.validator == "format"
            else:
                raise AssertionError("invalid URL accepted")
        assert "d42" not in sys.modules
        assert "jj" not in sys.modules
        """,
        block=("d42", "jj"),
    )
    assert result.returncode == 0, result.stderr
