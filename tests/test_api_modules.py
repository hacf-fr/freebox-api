"""Every one-request API method sends its request through Access."""

import ast
import asyncio
import inspect
import textwrap
import types
import typing
from collections.abc import Callable
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock

import pytest

from freebox_api import Freepybox
from freebox_api.access import Access

VERBS = ("get", "post", "put", "delete")
# Fewer would mean the scan below silently stopped finding methods
MINIMUM_METHODS = 150


def api_classes() -> Iterator[type]:
    """The API classes imported by aiofreepybox (fbx.tv, fbx.home...)."""
    module = inspect.getmodule(Freepybox)
    for value in vars(module).values():
        if inspect.isclass(value) and value.__module__.startswith("freebox_api.api."):
            yield value


def request_verb(method: Callable[..., Any]) -> tuple[str, bool] | None:
    """Verb of a method whose body is ``[return] await self._access.<verb>(...)``,
    and whether it returns the result."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(method)))
    function = tree.body[0]
    assert isinstance(function, ast.AsyncFunctionDef)
    body = [
        node
        for node in function.body
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
    ]
    if len(body) != 1 or not isinstance(body[0], (ast.Return, ast.Expr)):
        return None
    returns = isinstance(body[0], ast.Return)
    call = body[0].value
    if not (isinstance(call, ast.Await) and isinstance(call.value, ast.Call)):
        return None
    target = call.value.func
    if (
        isinstance(target, ast.Attribute)
        and target.attr in VERBS
        and isinstance(target.value, ast.Attribute)
        and target.value.attr == "_access"
    ):
        return target.attr, returns
    return None


def one_request_methods() -> Iterator[tuple[type, str, str, bool]]:
    for cls in api_classes():
        for name, method in inspect.getmembers(cls, inspect.iscoroutinefunction):
            if not name.startswith("_") and (found := request_verb(method)):
                yield cls, name, *found


def sample(hint: Any) -> Any:
    """A value of the type ``hint`` (unannotated: a string)."""
    origin = typing.get_origin(hint)
    if hint is type(None):
        return None
    if origin in (typing.Union, types.UnionType):
        options = [arg for arg in typing.get_args(hint) if arg is not type(None)]
        return sample(options[0])
    if typing.is_typeddict(hint):
        return {
            key: sample(value)
            for key, value in typing.get_type_hints(hint).items()
            if key in hint.__required_keys__
        }
    if origin is dict or hint is dict:
        args = typing.get_args(hint)
        return {"key": sample(args[1])} if args else {}
    if origin is list or hint is list:
        return []
    return {bool: True, int: 1, float: 1.0}.get(hint, "value")


def hints(method: Callable[..., Any]) -> dict[str, Any]:
    return typing.get_type_hints(method)


METHODS = list(one_request_methods())


@pytest.mark.parametrize(
    ("cls", "name", "verb", "returns"),
    METHODS,
    ids=[f"{cls.__name__}.{name}" for cls, name, _, _ in METHODS],
)
def test_one_request_method(cls: type, name: str, verb: str, returns: bool) -> None:
    access = MagicMock(spec=Access)
    method = getattr(cls(access), name)
    types_ = hints(method)
    # The box answers what the method announces (typeguard checks it)
    answer = sample(types_.get("return", dict[str, Any])) if returns else {}
    for each in VERBS:
        setattr(access, each, AsyncMock(return_value=answer))
    arguments = [
        sample(types_.get(parameter.name, str))
        for parameter in inspect.signature(method).parameters.values()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind is not inspect.Parameter.VAR_KEYWORD
    ]

    result = asyncio.run(method(*arguments))

    getattr(access, verb).assert_awaited_once()
    assert isinstance(getattr(access, verb).await_args.args[0], str)
    assert result == (answer if returns else None)
    for other in set(VERBS) - {verb}:
        getattr(access, other).assert_not_awaited()


def test_methods_found() -> None:
    """The scan finds the API methods (guards against a silent empty list)."""
    assert len(METHODS) > MINIMUM_METHODS
