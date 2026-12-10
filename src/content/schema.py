from __future__ import annotations

from typing import TYPE_CHECKING, Self

import strawberry

from kausal_common.i18n.helpers import convert_language_code
from kausal_common.strawberry.registry import register_strawberry_type

from content.terms import Concept

if TYPE_CHECKING:
    from content.terms import TermForms

PlanTermConcept = strawberry.enum(Concept, name='PlanTermConcept', description='A concept whose term a plan can choose')


@register_strawberry_type
@strawberry.type(name='PlanTermForm', description='One grammatical form of a term')
class PlanTermFormNode:
    name: str = strawberry.field(description="The form's name, e.g. `sg` (singular) or `pl` (plural)")
    value: str = strawberry.field(description='The form, in mid-sentence case')


@register_strawberry_type
@strawberry.type(name='PlanTermAttribute', description='A grammatical property of a term, e.g. its gender')
class PlanTermAttributeNode:
    name: str
    value: str


@register_strawberry_type
@strawberry.type(name='PlanTerm', description='The word a plan uses for a concept, in one language')
class PlanTermNode:
    concept: PlanTermConcept  # type: ignore[valid-type]
    language: str = strawberry.field(description='The language, as an ISO code (e.g. `de-CH`)')
    forms: list[PlanTermFormNode] = strawberry.field(
        description=(
            'Every form the language has, fallbacks applied. Forms are in mid-sentence case: '
            'upper-case the first character at the start of a sentence.'
        )
    )
    attributes: list[PlanTermAttributeNode]
    is_custom: bool = strawberry.field(description='Whether the plan has its own term, rather than a preset')

    @classmethod
    def from_term(cls, term: TermForms) -> Self:
        return cls(
            concept=term.concept,
            language=convert_language_code(term.language, 'iso'),
            forms=[PlanTermFormNode(name=name, value=value) for name, value in term.all_forms().items()],
            attributes=[PlanTermAttributeNode(name=name, value=value) for name, value in term.attributes.items()],
            is_custom=term.is_custom,
        )
