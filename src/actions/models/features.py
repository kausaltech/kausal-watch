from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

import reversion
from django.core.exceptions import ValidationError
from django.db import models
from django.utils.translation import gettext_lazy as _

from aplans.utils import PlanRelatedModelWithRevision

from content.terms import admin_term_gettext_lazy

if TYPE_CHECKING:
    from wagtail.models import Workflow

    from kausal_common.models.types import FK

    from admin_site.permissions import PlanSpecificSingletonModelPermissionPolicy


class OrderBy(models.TextChoices):
    NONE = 'none', _('No ordering')
    NAME = 'name', _('Order by name')


@reversion.register()
class PlanFeatures(PlanRelatedModelWithRevision):
    class ContactPersonsPublicData(models.TextChoices):
        NONE = 'none', _('Do not show contact persons publicly')
        NAME = 'name', _('Show only name, role and affiliation')
        ALL = 'all', _('Show all information')
        ALL_FOR_AUTHENTICATED = 'all_for_authenticated', _('Show all information but only for authenticated users')

    plan = models.OneToOneField('actions.Plan', related_name='features', on_delete=models.CASCADE)
    allow_images_for_actions = models.BooleanField(
        default=True,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('[[action:pl]] can have images'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Should individual [[action:pl]] be allowed to have custom images?'),
    )
    show_admin_link = models.BooleanField(
        default=False,
        verbose_name=_('Show admin link'),
        help_text=_('Should the public website contain a link to the admin login?'),
    )
    show_login_link_in_public_ui = models.BooleanField(
        default=True,
        db_column='allow_public_site_login',
        verbose_name=_('Show the sign-in link in the public UI'),
        help_text=_(
            'Should the public website offer a link to sign in? Signing in is always possible; '
            'some plans simply have no use for the link and would rather not show it.'
        ),
    )

    contact_persons_public_data = models.CharField(
        max_length=50,
        choices=ContactPersonsPublicData.choices,
        default=ContactPersonsPublicData.ALL,
        verbose_name=_('Publicly visible data about contact persons'),
        help_text=_('Choose which information about contact persons is visible in the public UI'),
    )
    contact_persons_show_picture = models.BooleanField(
        default=True,
        verbose_name=_('Show profile pictures for contact persons'),
        help_text=_('Should profile pictures be shown for contact persons in the public UI?'),
    )
    contact_persons_show_organization_ancestors = models.BooleanField(
        default=True,
        verbose_name=_('Show organization ancestors in contact details of contact persons'),
        help_text=_(
            "When displaying a contact person's contact details, should the contact person's organization be "
            'displayed along with all its ancestors?',
        ),
    )
    contact_persons_hide_moderators = models.BooleanField(
        default=False,
        verbose_name=_('Hide moderators from the contact persons'),
        help_text=_('Should moderators be hidden from the visible contact persons in the public UI?'),
    )
    has_action_identifiers = models.BooleanField(
        default=True,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('[[action:pl]] have identifiers'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Set if [[action:pl]] in the plan are identified by meaningful identifiers'),
    )
    show_action_identifiers = models.BooleanField(
        default=True,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Show identifiers ([[action:pl]])'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Set if [[action:pl]] should be shown with their identifiers in the public UI'),
    )
    has_action_contact_person_roles = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Contact persons have different roles ([[action:pl]])'),
        help_text=_('Set if there are separate contact persons with publishing rights and others who can only suggest changes'),
    )
    minimal_statuses = models.BooleanField(
        default=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('Minimal statuses'),
        help_text=_(
            # Translators: no word for "action" on purpose, as plans use their own word.
            'Set to prevent showing status-specific graphs '
            "and other elements if statuses aren't systematically used in this plan",
        ),
    )
    has_action_official_name = models.BooleanField(
        default=False,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('Has official name field'),
        help_text=_('Set if the plan uses the official name field'),
    )
    has_action_lead_paragraph = models.BooleanField(
        default=True,
        # Translators: no word for "action" on purpose, as plans use their own word.
        verbose_name=_('Has lead paragraph field'),
        # Translators: no word for "action" on purpose, as plans use their own word.
        help_text=_('Set if the plan uses the lead paragraph field'),
    )
    has_action_primary_orgs = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Primary organizations in use ([[action:pl]])'),
        help_text=admin_term_gettext_lazy(
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'Set if [[action:pl]] clearly belong to a primary organization (such as multi-city plans)'
        ),
    )
    enable_search = models.BooleanField(
        default=True,
        verbose_name=_('Enable site search'),
        help_text=_('Enable site-wide search functionality'),
    )
    enable_indicator_comparison = models.BooleanField(
        default=True,
        verbose_name=_('Enable indicator comparison'),
        help_text=_('Set to enable comparing indicators between organizations'),
    )
    enable_indicator_factors = models.BooleanField(
        default=False,
        verbose_name=_('Enable indicator factors'),
        help_text=_('Enable computed factor values for indicators.'),
    )
    indicator_ordering = models.CharField(
        max_length=50,
        choices=OrderBy.choices,
        default=OrderBy.NONE,
        verbose_name=_('Indicator order'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Choose how to order indicators on the pages where [[action:pl]] are shown'),
    )
    moderation_workflow: FK[Workflow | None] = models.ForeignKey(
        'wagtailcore.WorkFlow',
        default=None,
        null=True,
        blank=True,
        help_text=_('Set to enable drafting and reviewing functionality and choose the desired workflow for reviewing'),
        on_delete=models.PROTECT,
    )
    display_field_visibility_restrictions = models.BooleanField(
        default=False,
        verbose_name=_('Display field visibility as a label in edit views'),
        help_text=_(
            'For plans which have field-specific visibility restrictions, '
            'show to users which fields are public and which are restricted.',
        ),
    )
    output_report_action_print_layout = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Include [[action:pl]] in print layout in reports'),
        help_text=admin_term_gettext_lazy(
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'In the report spreadsheet output, include a sheet with all [[action:pl]] in a layout optimized for printing.',
        ),
    )
    password_protected = models.BooleanField(
        default=False,
        verbose_name=_('Password protected'),
        help_text=_('Is this plan password protected?'),
    )
    indicators_open_in_modal = models.BooleanField(
        default=False,
        verbose_name=_('Indicators open in modal'),
        help_text=_('Should indicators open only in a modal dialog in the public UI?'),
    )
    enable_change_log = models.BooleanField(
        default=False,
        verbose_name=_('Enable change history messages'),
        help_text=admin_term_gettext_lazy(
            # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
            'Prompt users to add a public change history message after they have edited [[action:pl]], indicators, or categories.'
        ),
    )
    enable_community_engagement = models.BooleanField(
        default=False,
        verbose_name=_('Enable community engagement'),
        help_text=_('Enable community engagement features such as pledges for this plan.'),
    )
    enable_community_engagement_accounts = models.BooleanField(
        default=False,
        # Pods of the previous release insert features rows without this column during the rollout.
        db_default=False,
        verbose_name=_('Offer accounts for community engagement'),
        help_text=_(
            'Let people create an account with their email after committing to a pledge, so they can come back to '
            'their pledges. When off, everyone takes part anonymously.'
        ),
    )
    enable_access_requests = models.BooleanField(
        default=False,
        # Pods of the previous release insert features rows without this column during the rollout.
        db_default=False,
        verbose_name=_('Enable access requests'),
        help_text=_(
            'Let visitors of an internal plan ask for access to its public site. Plan admins approve or reject the requests.'
        ),
    )
    enable_action_pdf_export_in_public_ui = models.BooleanField(
        default=False,
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        verbose_name=admin_term_gettext_lazy('Enable PDF export in public UI ([[action:pl]])'),
        # Translators: [[action]] / [[action:pl]] (keep as is): the plan's word for "action", nominative sg. / pl.
        help_text=admin_term_gettext_lazy('Enable users of the public UI to export [[action:pl]] to PDF.'),
    )
    hide_from_search_engines = models.BooleanField(
        default=False,
        verbose_name=_('Hide published plan from search engines'),
        help_text=_(
            'If set, the public production site of a published plan will instruct search engines not to index any of its pages. '
            'Unpublished plans and preview sites are always excluded from indexing regardless of this setting.'
        ),
    )
    has_action_task_assignees = models.BooleanField(
        default=False,
        verbose_name=_('Assign responsible parties and contact persons to tasks'),
        help_text=_(
            'Should the organizations and people responsible for an individual task be recorded? '
            'Off by default; the assignments are hidden everywhere while it is off, including in plans '
            'that already have some.'
        ),
    )

    present_plan_hierarchy_as_peers = models.BooleanField(
        default=False,
        # The column keeps the name the field was born with: renaming it would
        # break pods still running the previous release, which select it by
        # name, and there is nothing to gain from that.
        db_column='show_parent_plan_in_plan_switcher',
        verbose_name=_('Present the parent-child plans as peers'),
        help_text=_(
            'If this is a parent plan, consider it one more peer among related plans and show it in selectors. '
            'If this is a child plan, consider its parent as one more peer among related plans and show it in '
            'selectors. Should be enabled both in parent and child plans when the parent is not considered an '
            'umbrella plan.'
        ),
    )

    class AccessibilityConformanceLevel(models.TextChoices):
        DEFAULT = 'default', 'No extra accessibility fixes active'
        HIGH = 'high', 'This plan requires extra accessibility fixes'

    # This feature is intentionally hidden from the admin UI.
    # Only change from the default if the plan needs this.
    admin_accessibility_conformance_level = models.CharField(
        max_length=50,
        choices=AccessibilityConformanceLevel.choices,
        default=AccessibilityConformanceLevel.DEFAULT,
    )

    class Meta:
        verbose_name = _('plan feature')
        verbose_name_plural = _('plan features')

    @classmethod
    def permission_policy(cls) -> PlanSpecificSingletonModelPermissionPolicy:
        from admin_site.permissions import PlanSpecificSingletonModelPermissionPolicy

        return PlanSpecificSingletonModelPermissionPolicy(cls)

    def __str__(self) -> str:
        return 'Features for %s' % self.plan

    def clean(self) -> None:
        super().clean()
        if self.contact_persons_hide_moderators and not self.has_action_contact_person_roles:
            # Without roles, every new contact person is a moderator, so all of them would be hidden. Not tied to a field,
            # as plan admins don't have these in their form.
            raise ValidationError(_('Hiding moderators requires contact persons to have different roles.'))
        if self.enable_community_engagement and self.plan.primary_client_id is None:
            raise ValidationError({
                'enable_community_engagement': _('Community engagement requires a primary client to be set on the plan.'),
            })
        if self.enable_community_engagement_accounts and not self.enable_community_engagement:
            raise ValidationError({
                'enable_community_engagement_accounts': _('Accounts require community engagement to be enabled.'),
            })
        if self.enable_community_engagement_accounts and not self.plan.pledge_terms_url:
            raise ValidationError({
                'enable_community_engagement_accounts': _(
                    'Add a link to the terms of use in the plan settings (Community engagement tab) before offering accounts.'
                ),
            })

    @property
    def public_contact_persons(self) -> bool:
        return self.contact_persons_public_data not in (
            self.ContactPersonsPublicData.NONE,
            self.ContactPersonsPublicData.ALL_FOR_AUTHENTICATED,
        )

    @property
    def enable_moderation_workflow(self) -> bool:
        return self.moderation_workflow is not None

    public_fields: ClassVar = [
        'allow_images_for_actions',
        'show_admin_link',
        'public_contact_persons',
        'contact_persons_public_data',
        'contact_persons_show_organization_ancestors',
        'contact_persons_hide_moderators',
        'has_action_identifiers',
        'has_action_official_name',
        'has_action_lead_paragraph',
        'has_action_primary_orgs',
        'enable_search',
        'enable_indicator_comparison',
        'minimal_statuses',
        'has_action_contact_person_roles',
        'show_login_link_in_public_ui',
        'contact_persons_show_picture',
        'indicators_open_in_modal',
        'enable_change_log',
        'enable_community_engagement',
        'enable_community_engagement_accounts',
        'enable_access_requests',
        'enable_action_pdf_export_in_public_ui',
        'enable_indicator_factors',
        'hide_from_search_engines',
        'present_plan_hierarchy_as_peers',
        'has_action_task_assignees',
    ]
