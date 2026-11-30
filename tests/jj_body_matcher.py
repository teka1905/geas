"""Тестовый плагин JJ для проверки пользовательского matcher по настоящему HTTP."""

import json
from typing import Any

import jj
from jj.matchers import RequestMatcher
from jj.resolvers import Resolver
from packed import packable


@packable("geas.tests.ObjectBodyMatcher")
class ObjectBodyMatcher(RequestMatcher):
    def __init__(self, expected: dict[str, Any], *, resolver: Resolver = jj.App.resolver) -> None:
        super().__init__(resolver=resolver)
        self.expected_json = json.dumps(expected, sort_keys=True, allow_nan=False)

    async def match(self, request: jj.Request) -> bool:
        try:
            actual_json = json.dumps(await request.json(), sort_keys=True, allow_nan=False)
        except ValueError:
            return False
        return actual_json == self.expected_json

    def __packed__(self) -> dict[str, Any]:
        return {"expected_json": self.expected_json}

    @classmethod
    def __unpacked__(cls, *, expected_json: str, resolver: Resolver) -> "ObjectBodyMatcher":
        return cls(json.loads(expected_json), resolver=resolver)


if __name__ == "__main__":
    # К моменту запуска JJ класс уже зарегистрирован в packed серверного процесса.
    import runpy

    runpy.run_module("jj", run_name="__main__")
