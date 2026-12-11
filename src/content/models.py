from __future__ import annotations

import unicodedata
from typing import TYPE_CHECKING, ClassVar, Self

import reversion
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F
from django.db.models.functions import Lower
from django.utils.translation import gettext, gettext_lazy as _, pgettext_lazy
from modeltrans.fields import TranslationField
from wagtail.fields import RichTextField

import sentry_sdk

from kausal_common.i18n.helpers import convert_language_code

from aplans.utils import PlanRelatedModelWithRevision

from content.terms import (
    FORBIDDEN_FORM_CHARACTERS,
    MAX_FORM_LENGTH,
    SINGULAR,
    Concept,
    TermForms,
    attribute_names,
    form_specs,
    normalize_language,
)

if TYPE_CHECKING:
    from kausal_common.models.types import FK

    from actions.models.plan import Plan
    from content.permissions import SiteGeneralContentPermissionPolicy


@reversion.register()
class SiteGeneralContent(PlanRelatedModelWithRevision):
    # The `*_term` fields choose the plan's preset term for each concept. The forms of the presets
    # are in `content.terms.PRESETS`; a plan's own terms (`PlanTerm`) take precedence. Get a
    # plan's term with `plan.get_term(Concept.ACTION)`, not from these fields.
    class ActionTerm(models.TextChoices):
        ACTION = 'action', pgettext_lazy('Action model', 'Action')
        STRATEGY = 'strategy', _('Strategy')
        CASE_STUDY = 'case_study', _('Case study')

    class ActionTaskTerm(models.TextChoices):
        TASK = 'task', _('Task')
        MILESTONE = 'milestone', _('Milestone')

    class OrganizationTerm(models.TextChoices):
        ORGANIZATION = 'organization', _('Organization')
        DIVISION = 'division', _('Division')

    class IndicatorTerm(models.TextChoices):
        INDICATOR = 'indicator', _('Indicator')
        MEASURE = 'measure', _('Measure')

    plan = models.OneToOneField(
        'actions.Plan',
        related_name='general_content',
        verbose_name=_('plan'),
        on_delete=models.CASCADE,
        unique=True,
    )
    site_title = models.CharField(max_length=150, verbose_name=_('site title'), blank=True)
    site_description = models.CharField(max_length=150, verbose_name=_('site description'), blank=True)
    owner_url = models.URLField(blank=True, verbose_name=_('URL for the owner of the site'))
    owner_name = models.CharField(blank=True, max_length=150, verbose_name=_('Name of the owner of the site'))

    official_name_description = models.CharField(
        max_length=200,
        verbose_name=_('official name description'),
        help_text=_('The text to show when displaying official content'),
        blank=True,
    )
    copyright_text = models.CharField(max_length=150, verbose_name=_('copyright text'), blank=True)
    creative_commons_license = models.CharField(
        blank=True,
        max_length=150,
        default='CC BY 4.0',
        verbose_name=_('creative commons license'),
        help_text=_('If the site is under a Creative Commons license, which CC license it is'),
    )
    github_api_repository = models.URLField(blank=True, verbose_name=_('Link to GitHub repository for API'))
    github_ui_repository = models.URLField(blank=True, verbose_name=_('Link to GitHub repository for UI'))
    action_term = models.CharField(
        max_length=30,
        choices=ActionTerm.choices,
        verbose_name=_("Term to use for 'action'"),
        default=ActionTerm.ACTION,
    )
    action_task_term = models.CharField(
        max_length=30,
        choices=ActionTaskTerm.choices,
        verbose_name=_("Term to use for 'task'"),
        default=ActionTaskTerm.TASK,
    )
    organization_term = models.CharField(
        max_length=30,
        choices=OrganizationTerm.choices,
        verbose_name=_("Term to use for 'organization'"),
        default=OrganizationTerm.ORGANIZATION,
    )
    indicator_term = models.CharField(
        max_length=30,
        choices=IndicatorTerm.choices,
        verbose_name=_("Term to use for 'indicator'"),
        default=IndicatorTerm.INDICATOR,
    )
    sitewide_announcement = RichTextField[str | None, str | None](
        blank=True,
        null=True,
        verbose_name=_('Sitewide announcement'),
        help_text=_('A message prominently displayed in a banner at the top of every page on the public website'),
        editor='very-limited-with-links',
    )

    i18n = TranslationField(
        fields=[
            'site_title',
            'site_description',
            'official_name_description',
            'copyright_text',
            'creative_commons_license',
            'owner_name',
            'owner_url',
        ],
        default_language_field='plan__primary_language_lowercase',
    )

    public_fields: ClassVar = [
        'id',
        'site_title',
        'site_description',
        'owner_url',
        'owner_name',
        'official_name_description',
        'copyright_text',
        'creative_commons_license',
        'github_api_repository',
        'github_ui_repository',
        'action_term',
        'action_task_term',
        'organization_term',
        'indicator_term',
        'sitewide_announcement',
    ]

    class Meta:
        verbose_name = _('site general content')
        verbose_name_plural = _('site general contents')

    @classmethod
    def permission_policy(cls) -> SiteGeneralContentPermissionPolicy:
        from content.permissions import SiteGeneralContentPermissionPolicy

        return SiteGeneralContentPermissionPolicy(cls)

    def __str__(self):
        if self.plan:
            return str(self.plan)
        return '[unknown]'


class PlanTerm(models.Model):
    """
    A plan's own term for a concept ("action", "task", ...) in one language.

    Without a row, the plan uses its preset (`SiteGeneralContent.action_term` etc.). The forms are
    stored exactly as entered, in mid-sentence case; nothing is derived from another form.
    """

    class ReviewStatus(models.TextChoices):
        REVIEWED = 'reviewed', _('Reviewed')
        # For forms filled in by a machine (e.g. an LLM suggestion) that nobody has checked yet
        UNREVIEWED = 'unreviewed', _('Not reviewed')

    plan: FK[Plan] = models.ForeignKey('actions.Plan', on_delete=models.CASCADE, related_name='terms', verbose_name=_('plan'))
    concept = models.CharField(max_length=30, choices=[(c.value, c.label) for c in Concept], verbose_name=_('concept'))
    language = models.CharField(max_length=8, verbose_name=_('language'))
    forms = models.JSONField[dict[str, str], dict[str, str]](default=dict, verbose_name=_('forms'))
    attributes = models.JSONField[dict[str, str], dict[str, str]](default=dict, blank=True, verbose_name=_('attributes'))
    review_status = models.CharField(
        max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.REVIEWED, verbose_name=_('review status')
    )
    created_at = models.DateTimeField(auto_now_add=True, editable=False, verbose_name=_('created at'))
    modified_at = models.DateTimeField(auto_now=True, editable=False, verbose_name=_('modified at'))

    objects: ClassVar[models.Manager[Self]] = models.Manager()

    plan_id: int

    class Meta:
        verbose_name = _('plan term')
        verbose_name_plural = _('plan terms')
        constraints = [
            # Case-insensitive, so that 'de-CH' and 'de-ch' cannot both have a row
            models.UniqueConstraint(F('plan'), F('concept'), Lower('language'), name='unique_plan_term_per_language'),
        ]

    def __str__(self):
        return f'{self.plan_id} {self.concept} [{self.language}]: {self.forms.get(SINGULAR, "")}'

    def save(self, *args, **kwargs):
        # One spelling per language ('de-CH'), whatever the writer used
        try:
            self.language = canonical_language(self.language)
        except ValueError:
            # Only `clean()` can refuse it; a direct ORM write stores the row, which no lookup uses
            sentry_sdk.capture_message(
                'Plan term saved in an unsupported language', level='warning', extras={'language': self.language}
            )
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        try:
            self.language = canonical_language(self.language)
        except ValueError:
            raise ValidationError({
                'language': gettext('Unsupported language: %(language)s') % {'language': self.language}
            }) from None
        errors = validate_term_forms(self.language, self.forms) + validate_term_attributes(self.language, self.attributes)
        if errors:
            raise ValidationError({'forms': errors})

    def to_term_forms(self, language: str | None = None) -> TermForms:
        return TermForms(
            concept=Concept(self.concept),
            language=normalize_language(language or self.language),
            forms=dict(self.forms),
            attributes=dict(self.attributes),
            is_custom=True,
        )


def canonical_language(language: str) -> str:
    """Return a supported language code in ISO spelling ('de-CH'); raise `ValueError` for any other code."""
    supported = {normalize_language(code): code for code, _name in settings.LANGUAGES}
    code = supported.get(normalize_language(language))
    if code is None:
        raise ValueError(f'Unsupported language: {language}')
    return convert_language_code(code, 'iso')


# What makes spreadsheet software take a cell for a formula
FORMULA_PREFIXES = ('=', '+', '-', '@')


def validate_form_value(value: object) -> list[str]:
    """Return the problems with one form's value; an empty list if there are none."""
    if not isinstance(value, str) or not value.strip():
        return [gettext('A form must not be empty.')]
    errors = []
    if value != value.strip():
        errors.append(gettext('A form must not start or end with a space.'))
    if len(value) > MAX_FORM_LENGTH:
        errors.append(gettext('A form may have at most %(max)d characters.') % {'max': MAX_FORM_LENGTH})
    if any(unicodedata.category(char)[0] == 'C' or unicodedata.category(char) in ('Zl', 'Zp') for char in value):
        errors.append(gettext('A form must not contain line breaks or other control characters.'))
    if value.startswith(FORMULA_PREFIXES):
        # A spreadsheet would take a heading made of the term (in a CSV export, say) for a formula
        errors.append(
            gettext('A form must not start with any of these characters: %(chars)s') % {'chars': ' '.join(FORMULA_PREFIXES)}
        )
    forbidden = sorted(set(value) & FORBIDDEN_FORM_CHARACTERS)
    if forbidden:
        errors.append(gettext('A form must not contain these characters: %(chars)s') % {'chars': ' '.join(forbidden)})
    return errors


def validate_term_forms(language: str, forms: object) -> list[str]:
    """Check the forms of a term against the forms the language has."""
    if not isinstance(forms, dict):
        return [gettext('The forms must be a mapping from form name to value.')]
    specs = form_specs(language)
    errors = [
        gettext('Unknown form "%(name)s" for language %(language)s.') % {'name': name, 'language': language}
        for name in forms
        if name not in specs
    ]
    errors += [
        gettext('The form "%(name)s" is required.') % {'name': spec.name}
        for spec in specs.values()
        if spec.fallback is None and spec.name not in forms
    ]
    for name, value in forms.items():
        errors += [f'{name}: {error}' for error in validate_form_value(value)]
    return errors


def validate_term_attributes(language: str, attributes: object) -> list[str]:
    if not isinstance(attributes, dict):
        return [gettext('The attributes must be a mapping from attribute name to value.')]
    allowed = attribute_names(language)
    return [
        gettext('Unknown attribute "%(name)s" for language %(language)s.') % {'name': name, 'language': language}
        for name in attributes
        if name not in allowed
    ]
