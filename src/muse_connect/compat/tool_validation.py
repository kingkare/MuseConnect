"""Compile local-only JSON Schemas and describe violations without quoting their data."""

from __future__ import annotations

from itertools import islice
from typing import Any

from jsonschema import Draft7Validator, Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.protocols import Validator
from referencing import Registry, Resource
from referencing.exceptions import CannotDetermineSpecification, Unresolvable
from referencing.jsonschema import DRAFT7, DRAFT202012

from muse_connect.compat.schema import CompatError, CompatTool

_DRAFTS = {
    "http://json-schema.org/draft-07/schema": (Draft7Validator, DRAFT7),
    "https://json-schema.org/draft/2020-12/schema": (Draft202012Validator, DRAFT202012),
}
_REFS = ("$ref", "$dynamicRef", "$recursiveRef")


def compile_tools(tools: tuple[CompatTool, ...]) -> dict[str, Validator]:
    result: dict[str, Validator] = {}
    for tool in tools:
        try:
            schema = tool.schema
            uri = schema.get("$schema") if isinstance(schema, dict) else None
            if uri is None and not (isinstance(schema, dict) and "$schema" in schema):
                validator, specification = Draft202012Validator, DRAFT202012
            else:
                validator, specification = _DRAFTS[uri.rstrip("#")]
            validator.check_schema(schema)
            root = specification.create_resource(schema)
            registry: Registry[Any] = Registry()  # The default retriever denies external lookups.
            resolver = registry.resolver_with_root(root)
            pending = [(root, resolver)]
            checked: set[int] = set()
            while pending:
                resource, scope = pending.pop()
                contents = resource.contents
                if id(contents) in checked:
                    continue
                checked.add(id(contents))
                if isinstance(contents, dict):
                    for key in _REFS:
                        if key not in contents:
                            continue
                        ref = contents[key]
                        if not isinstance(ref, str) or not ref.startswith("#"):
                            raise ValueError
                        target = scope.lookup(ref)
                        # Pointers can also name schemas outside standard $defs/definitions.
                        if not isinstance(target.contents, (dict, bool)):
                            raise ValueError
                        if id(target.contents) not in checked:
                            validator.check_schema(target.contents)
                        pending.append(
                            (
                                Resource.from_contents(
                                    target.contents, default_specification=specification
                                ),
                                target.resolver,
                            )
                        )
                pending.extend(
                    (child, scope.in_subresource(child)) for child in resource.subresources()
                )
            result[tool.name] = validator(schema, registry=registry)
        except (
            AttributeError,
            TypeError,
            KeyError,
            ValueError,
            RecursionError,
            SchemaError,
            CannotDetermineSpecification,
            Unresolvable,
        ):
            raise CompatError(
                "工具 JSON Schema 无效；请使用 Draft 2020-12 或 Draft 7 及有效的本地引用。",
                code="invalid_tool_schema",
                param=tool.param,
            ) from None
    return result


class InvalidToolReply(Exception):
    def __init__(self, issues: list[str]) -> None:
        self.issues = issues

    def repair_prompt(self) -> str:
        return (
            "上轮回复不符合客户端工具协议：\n"
            + "\n".join(self.issues[:6])
            + '\n请按本轮工具清单重新输出完整的 <muse_tool name="NAME">JSON_OBJECT</muse_tool> 调用。'
        )


def violations(validator: Validator, arguments: dict[str, Any]) -> list[str]:
    try:
        return list(
            dict.fromkeys(
                str(error.validator) if error.validator else "false schema"
                for error in islice(validator.iter_errors(arguments), 4)
            )
        )
    except (RecursionError, Unresolvable):
        return ["本地 Schema 引用"]
