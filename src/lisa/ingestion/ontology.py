"""The LinkML ontology: compact prompt description and validation of extracted entities."""

import json
import re
from pathlib import Path
from typing import Any

from linkml_runtime.utils.schemaview import SchemaView

ENTITY_ID_RE = re.compile(r"^life:[a-z_]+/[a-z0-9][a-z0-9._-]*$")
# Classes the model must not instantiate: the container, the source documents (created
# by the pipeline) and the user's own policy.
EXCLUDED = {"PersonalGraph", "Document", "ResolutionRule", "Any", "EvidenceRef"}
# Slots filled by the pipeline.
MANAGED = {"id", "evidence", "documents", "supporting_evidence", "contradicting_evidence"}
NUMBERS = {"integer": int, "float": float, "double": float, "decimal": float}
BUILTIN_PATTERNS = {
    "date": r"^\d{4}-\d{2}-\d{2}$",
    "datetime": r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}",
}


class Ontology:
    def __init__(self, path: Path) -> None:
        self.view = SchemaView(str(path))
        self.classes = self.view.all_classes()
        self.enums = self.view.all_enums()
        self.types = self.view.all_types()
        self._slots: dict[str, dict[str, Any]] = {}

    def slots(self, cls: str) -> dict[str, Any]:
        if cls not in self._slots:
            self._slots[cls] = {s.name: s for s in self.view.class_induced_slots(cls)}
        return self._slots[cls]

    def is_identified(self, cls: str) -> bool:
        return cls in self.classes and "id" in self.slots(cls)

    def is_extractable(self, cls: str) -> bool:
        return (
            self.is_identified(cls)
            and cls not in EXCLUDED
            and not self.classes[cls].abstract
            and not self.classes[cls].mixin
        )

    def labels(self, cls: str) -> list[str]:
        """The class and its ancestors, without mixins."""
        labels = [cls]
        while parent := self.classes[labels[-1]].is_a:
            labels.append(parent)
        return labels

    def unique_keys(self, cls: str) -> list[tuple[str, ...]]:
        if cls not in self.classes:
            return []
        keys = (
            tuple(key.unique_key_slots)
            for label in self.labels(cls)
            for key in self.classes[label].unique_keys.values()
        )
        return list(dict.fromkeys(key for key in keys if key and "id" not in key))

    def key_slots(self, cls: str) -> list[str]:
        return list(dict.fromkeys(slot for key in self.unique_keys(cls) for slot in key))

    def _range(self, slot: Any) -> str:
        return slot.range or self.view.schema.default_range or "string"

    def _describe_slot(self, name: str, slot: Any) -> str:
        target = self._range(slot)
        if target in self.enums:
            kind = "|".join(self.enums[target].permissible_values)
        elif self.is_identified(target):
            kind = f"->{target}"
        else:
            kind = target
        star = "*" if slot.required else ""
        many = "[]" if slot.multivalued else ""
        return f"{name}{star}:{kind}{many}"

    def describe(self, cls: str, names: tuple[str, ...]) -> str:
        """The given slots of `cls`, in the notation of `prompt`."""
        slots = self.slots(cls)
        return ", ".join(self._describe_slot(n, slots[n]) for n in names if n in slots)

    def prompt(self) -> str:
        """One line per class; `*` required, `[]` list, `->X` id of an X."""
        entities, values = [], []
        for cls, definition in self.classes.items():
            if cls in EXCLUDED or definition.abstract or definition.mixin:
                continue
            slots = ", ".join(
                self._describe_slot(name, slot)
                for name, slot in self.slots(cls).items()
                if name not in MANAGED
            )
            (entities if self.is_identified(cls) else values).append(f"{cls}: {slots}")
        types = [
            f"{name}: {t.pattern}" for name, t in self.types.items() if t.pattern and name != "uri"
        ]
        return "\n".join(
            ["## Entity classes", *entities, "## Value objects", *values, "## Formats", *types]
        )

    def _scalar(self, target: str, slot: Any, value: Any) -> Any:
        if isinstance(value, (dict, list)):
            raise ValueError("expected a single value")
        if target in self.enums:
            if value not in self.enums[target].permissible_values:
                raise ValueError(f"not a permissible value of {target}")
            return value
        base = target
        pattern = slot.pattern
        while base in self.types:
            pattern = pattern or self.types[base].pattern
            if base in NUMBERS or base == "boolean" or not self.types[base].typeof:
                break
            base = self.types[base].typeof
        if base == "boolean":
            if not isinstance(value, bool):
                raise ValueError("expected a boolean")
            return value
        if base in NUMBERS:
            if isinstance(value, bool):
                raise ValueError("expected a number")
            number = float(value)
            if NUMBERS[base] is int:
                if not number.is_integer():
                    raise ValueError("expected an integer")
                number = int(number)
            low, high = slot.minimum_value, slot.maximum_value
            if (low is not None and number < float(str(low))) or (
                high is not None and number > float(str(high))
            ):
                raise ValueError("out of range")
            return number
        value = str(value)
        pattern = pattern or BUILTIN_PATTERNS.get(base)
        if pattern and not re.search(pattern, value):
            raise ValueError(f"does not match {target} format")
        return value

    def _value(self, slot: Any, value: Any, warnings: list[str], where: str) -> Any:
        target = self._range(slot)
        if target == "Any":
            return value if isinstance(value, (str, int, float, bool)) else json.dumps(value)
        if self.is_identified(target):
            if not isinstance(value, str) or not ENTITY_ID_RE.match(value):
                raise ValueError("expected an entity id (life:<kind>/<slug>)")
            return value
        if target in self.classes:
            if not isinstance(value, dict):
                raise ValueError(f"expected a {target} object")
            cleaned = self.clean(target, value, warnings, where)
            if not cleaned:
                raise ValueError(f"empty {target}")
            return cleaned
        return self._scalar(target, slot, value)

    def clean(
        self,
        cls: str,
        properties: dict[str, Any],
        warnings: list[str],
        where: str,
        managed: set[str] = MANAGED,
    ) -> dict[str, Any]:
        """Keep the properties valid for `cls`; report the others in `warnings`."""
        slots = self.slots(cls)
        result: dict[str, Any] = {}
        for name, value in properties.items():
            if value is None or value == "" or value == []:
                continue
            slot = slots.get(name)
            if slot is None or name in managed:
                warnings.append(f"{where}: unknown property {name}")
                continue
            anything = self._range(slot) == "Any"
            values = value if isinstance(value, list) and not anything else [value]
            if not slot.multivalued and len(values) > 1:
                warnings.append(f"{where}.{name}: expected a single value")
                continue
            kept = []
            for item in values:
                try:
                    kept.append(self._value(slot, item, warnings, f"{where}.{name}"))
                except (ValueError, TypeError) as exc:
                    warnings.append(f"{where}.{name}: {exc}")
            if kept:
                result[name] = kept if slot.multivalued else kept[0]
        return result

    def missing_required(self, cls: str, properties: dict[str, Any]) -> list[str]:
        return [
            name
            for name, slot in self.slots(cls).items()
            if slot.required and name not in properties and name != "id"
        ]

    def reference_target(self, cls: str, name: str) -> str | None:
        """The class a slot points to, or None if it is not a reference."""
        target = self._range(self.slots(cls)[name])
        return target if self.is_identified(target) else None

    def object_class(self, cls: str, name: str) -> str | None:
        """The value-object class of a slot, or None."""
        target = self._range(self.slots(cls)[name])
        if target in self.classes and target != "Any" and not self.is_identified(target):
            return target
        return None
