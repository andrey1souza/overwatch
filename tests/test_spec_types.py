"""The engine keeps the model's state as the model declares it: spec/Overwatch.tla names the part of the system that
owns each variable, and each part the engine owns is the dataclass of the same name in engine/model.py, whose fields
are exactly that part's variables, of the types TypeOK gives them. A replay can then compare the engine's state with
TLC's by equality, with no function or second name between them to hide a difference.

Copyright (c) 2026 benomahony. SPDX-License-Identifier: MIT
"""
from __future__ import annotations

import collections.abc
import dataclasses
import re
import sys
import typing
import unittest

import paths
import model

# The parts no record of the engine's holds: the world the engine observes, a ghost only the properties read, and the
# state of the host that tells the agent, which the host's own record mirrors.
UNOWNED = {"WorldState", "GhostState", "HostState"}
# The model's records in the engine: every dataclass engine/model.py defines, by name.
RECORDS = {name: value for name, value in vars(model).items()
           if dataclasses.is_dataclass(value) and isinstance(value, type) and value.__module__ == model.__name__}
# What the model's bounded sets stand for: a workspace version, a failure's name, a set of failures, a truth value.
CARRIERS = {"Versions": "Version", "Names": "Name", "Results": "frozenset<Name>", "Outcomes": "frozenset<Name>", "BOOLEAN": "bool"}
GROUP = re.compile(r"^(\w+State) == <<([^>]*)>>$", re.MULTILINE)
# A named set of records, such as Report == [known : BOOLEAN, ...], which the engine's record of that name mirrors.
RECORD_SET = re.compile(r"^(\w+) == (\[\w+ : .*\])$", re.MULTILINE)
VARIABLES = re.compile(r"^VARIABLES\n(.*?)\n\n", re.MULTILINE | re.DOTALL)
TYPE_OK = re.compile(r"^TypeOK ==\n(.*?)\n\n", re.MULTILINE | re.DOTALL)
MEMBERSHIP = re.compile(r"^(\w+) (\\in|\\subseteq) (.+)$")
BOUND = r"(?:\(\w+(?: \+ \d+)?\)|\w+)"
RANGE = re.compile(rf"{BOUND}\.\.{BOUND}")
STRINGS = re.compile(r'\{\s*("[^{}]*")\s*\}')
INNERMOST = re.compile(r"\[([^\[\]]*)\]|Seq\(([^()]*)\)")
# How deeply TypeOK may nest records, functions and sequences; each pass of normal_form undoes one level.
NESTING = 8


def snake(name: str) -> str:
    """name, a camelCase TLA+ identifier, as the snake_case Python field that holds it."""
    assert name.isidentifier(), f"{name!r} is not an identifier of the model"
    field = re.sub(r"(?<!^)([A-Z])", r"_\1", name).lower()
    assert field.replace("_", "").isalnum(), f"{name} became {field}, which is no Python field name"
    return field


def split_top(text: str, separator: str) -> list[str]:
    """text split at each separator outside the angle brackets of a normal form, each part stripped."""
    assert separator and separator not in "<>", f"split_top cannot split at {separator!r}"
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        depth += (char == "<") - (char == ">")
        if depth == 0 and text.startswith(separator, index):
            parts.append(text[start:index].strip())
            start = index + len(separator)
    parts.append(text[start:].strip())
    assert depth == 0, f"{text!r} has unbalanced angle brackets"
    return [part for part in parts if part]


def record_form(fields: dict[str, str]) -> str:
    """The normal form of a record with fields, each a name with the normal form of its type."""
    assert all(name.isidentifier() for name in fields), f"record fields {list(fields)} are not all identifiers"
    form = "record<" + ",".join(f"{name}:{fields[name]}" for name in sorted(fields)) + ">"
    assert form.count("<") == form.count(">"), f"{form} lost an angle bracket"
    return form


def innermost(match: re.Match[str]) -> str:
    """The normal form of one record, function or sequence of the model whose parts are already in normal form."""
    body, element = match.group(1), match.group(2)
    assert (body is None) != (element is None), f"{match.group(0)!r} is neither a bracket nor a Seq"
    if element is not None:
        return f"tuple<{element.strip()}>"
    if "->" in body:
        domain, codomain = (part.strip() for part in body.split("->"))
        return f"Mapping<{domain},{codomain}>"
    return record_form({snake(name.strip()): kind.strip() for name, kind in (part.split(":", 1) for part in split_top(body, ","))})


def normal_form(text: str) -> str:
    """The normal form of a TypeOK set expression: its carriers named as the engine names them, each integer range
    int, and its records, functions and sequences rewritten innermost first, so it compares with python_form's."""
    form = RANGE.sub("int", " ".join(text.split()))
    for name, carrier in CARRIERS.items():
        form = re.sub(rf"\b{name}\b", carrier, form)
    form = STRINGS.sub(lambda match: "Literal<" + ",".join(sorted(item.strip().strip('"') for item in match.group(1).split(","))) + ">", form)
    for _ in range(NESTING):
        form = INNERMOST.sub(innermost, form)
    assert "[" not in form and "Seq(" not in form, f"TypeOK's {text!r} nests deeper than {NESTING} levels: {form}"
    return form


def spec_types(text: str) -> tuple[list[str], dict[str, list[str]], dict[str, str], dict[str, str]]:
    """From text, the model's source: its variables, its owner groups with theirs, each variable's type's normal form,
    and the normal form of each named set of records."""
    declared, body = VARIABLES.search(text), TYPE_OK.search(text)
    assert declared and body, "the model declares no VARIABLES or no TypeOK"
    groups = {name: [item.strip() for item in names.split(",")] for name, names in GROUP.findall(text)}
    record_sets = {name: normal_form(record) for name, record in RECORD_SET.findall(text)}
    kinds: dict[str, str] = {}
    for clause in (part.strip() for part in " ".join(body.group(1).split()).split("/\\")):
        match = MEMBERSHIP.match(clause)
        if match is None:
            assert not clause or "<=" in clause, f"TypeOK clause {clause!r} is neither a membership nor a bound"
            continue
        name, relation, kind = match.groups()
        kinds[name] = f"frozenset<{normal_form(kind)}>" if relation == "\\subseteq" else normal_form(kind)
    return [name.strip() for name in declared.group(1).split(",")], groups, kinds, record_sets


def parts_of(hint: object) -> tuple[str, list[tuple[str, object]]]:
    """How hint's normal form is made: a template whose {} take, in order, the normal forms of the named parts."""
    origin, arguments = typing.get_origin(hint), typing.get_args(hint)
    if dataclasses.is_dataclass(hint) or hasattr(hint, "__supertype__") or hint in (bool, int):
        return hint.__name__, []
    if origin is frozenset:
        return "frozenset<{}>", [("element", arguments[0])]
    if origin is tuple and len(arguments) == 2 and arguments[1] is Ellipsis:
        return "tuple<{}>", [("element", arguments[0])]
    if origin is typing.Literal:
        return "Literal<" + ",".join(sorted(arguments)) + ">", []
    if origin in (collections.abc.Mapping, dict):
        return "Mapping<{},{}>", [("key", arguments[0]), ("value", arguments[1])]
    return f"unmodelled<{hint!r}>", []


def python_form(hint: object) -> str:
    """The normal form of a Python type hint, in the terms normal_form gives the model's, built with a stack."""
    assert hint is not None, "a field has no type hint"
    done: list[str] = []
    todo: list[tuple[str, object]] = [("visit", hint)]
    for _ in range(1000):
        if not todo:
            break
        action, item = todo.pop()
        if action == "build":
            template, count = item
            taken = done[len(done) - count:]
            del done[len(done) - count:]
            done.append(template.format(*taken))
            continue
        template, parts = parts_of(item)
        todo.append(("build", (template, len(parts))))
        todo.extend(("visit", part) for _, part in reversed(parts))
    assert not todo and len(done) == 1, f"{hint!r} nests too deeply to put in normal form"
    return done[0]


def fields_of(record: type) -> dict[str, str]:
    """Each field of record, a dataclass, with the normal form of its type."""
    assert dataclasses.is_dataclass(record), f"{record} is not a dataclass; the model's records are dataclasses"
    hints = typing.get_type_hints(record, vars(sys.modules[record.__module__]))
    fields = {field.name: python_form(hints[field.name]) for field in dataclasses.fields(record)}
    assert len(fields) == len(dataclasses.fields(record)), f"{record.__name__} has fields of the same name"
    return fields


class SpecTypesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.variables, cls.groups, cls.kinds, record_sets = spec_types((paths.ROOT / "spec/Overwatch.tla").read_text())
        owned = {group: record_form({snake(name): cls.kinds[name] for name in names})
                 for group, names in cls.groups.items() if group not in UNOWNED}
        cls.expected = owned | record_sets
        assert cls.variables and owned and record_sets, "spec/Overwatch.tla gave no variables, owned parts or records"

    def test_every_variable_belongs_to_exactly_one_part(self) -> None:
        """Every variable the model declares is in exactly one owner group, and TypeOK gives each a type."""
        grouped = [name for group in self.groups.values() for name in group]
        self.assertEqual(sorted(grouped), sorted(self.variables), "each variable belongs to exactly one owner group")
        self.assertLessEqual(UNOWNED, set(self.groups), "each part no engine record holds is an owner group of the model")
        self.assertEqual(set(self.kinds), set(self.variables), "TypeOK gives every variable a type")

    def test_the_engine_names_its_records_as_the_model_does(self) -> None:
        """engine/model.py defines a record for each part the engine owns and each named set of records, and no other."""
        self.assertEqual(sorted(RECORDS), sorted(self.expected), "engine/model.py's records and the model's names differ")
        self.assertTrue(all(dataclasses.fields(record) for record in RECORDS.values()), "a record of the model with no fields")

    def test_each_record_has_the_models_fields_and_types(self) -> None:
        """Each record in engine/model.py has exactly the fields of the model's record of its name, of its types."""
        for name, expected in self.expected.items():
            with self.subTest(record=name):
                self.assertIn(name, RECORDS, f"engine/model.py has no record {name}")
                self.assertEqual(record_form(fields_of(RECORDS[name])), expected, f"model.{name} differs from the model's {name}")


if __name__ == "__main__":
    unittest.main()
