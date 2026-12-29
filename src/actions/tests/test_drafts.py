"""Changes saved through the draft layer land in the action's draft on moderated plans and live on the others."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from wagtail.models import Revision

import pytest

from actions.attributes import AttributeType as AttributeTypeWrapper
from actions.drafts import (
    UNCHANGED,
    ActionChanges,
    AttributeChange,
    ContactPersonChange,
    ResponsiblePartyChange,
    TaskChanges,
    save_action_changes,
)
from actions.models import Action, ActionContactPerson, ActionTask
from actions.models.attributes import AttributeType
from actions.tests import action_admin_helpers as h
from actions.tests.factories import (
    ActionContactFactory,
    ActionFactory,
    ActionResponsiblePartyFactory,
    ActionTaskFactory,
    AttributeTextFactory,
    AttributeTypeChoiceOptionFactory,
    AttributeTypeFactory,
    CategoryFactory,
    CategoryTypeFactory,
    PlanFactory,
)
from admin_site.models import BuiltInFieldCustomization
from audit_logging.models import PlanScopedModelLogEntry
from orgs.tests.factories import OrganizationFactory
from people.tests.factories import PersonFactory
from reports.tests.factories import ReportFactory, ReportTypeFactory

if TYPE_CHECKING:
    from actions.models import Plan
    from users.models import User

pytestmark = pytest.mark.django_db

Format = AttributeType.AttributeFormat
WHY = '<p data-block-key="why01">Why</p>'


@pytest.fixture
def plan() -> Plan:
    return PlanFactory.create()


@pytest.fixture
def moderated_plan(plan: Plan) -> Plan:
    h.enable_moderation(plan)
    return plan


def save(user: User, action: Action, **changes: Any):
    action.refresh_from_db()
    return save_action_changes(user, action.plan, [ActionChanges(action.pk, action.version, **changes)])


def live(action: Action) -> Action:
    return Action.objects.get(pk=action.pk)


def draft(action: Action) -> Action:
    return live(action).get_latest_revision_as_object()


def latest_content(action: Action) -> dict[str, Any]:
    revision = live(action).latest_revision
    assert revision is not None
    return revision.content


def publish(action: Action, user: User) -> None:
    revision = live(action).latest_revision
    assert revision is not None
    revision.publish(user=user)


def stored(attribute_type: AttributeType, action: Action) -> Any:
    return AttributeTypeWrapper.from_model_instance(attribute_type).get_attributes(live(action))


def action_attribute_type(plan: Plan, fmt: AttributeType.AttributeFormat, **kwargs: Any) -> AttributeType:
    return AttributeTypeFactory.create(
        object_content_type=ContentType.objects.get_for_model(Action), scope=plan, format=fmt, **kwargs
    )


class TestSaving:
    def test_moderated_plan_saves_a_draft(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan, name='Published')
        user = h.make_contact_person(action)

        result = save(user, action, fields={'name': 'Drafted'})

        assert live(action).name == 'Published'
        assert live(action).has_unpublished_changes
        assert draft(action).name == 'Drafted'
        assert result.revisions[0].user == user
        assert result.outdated_action_ids == []
        assert PlanScopedModelLogEntry.objects.filter(object_id=str(action.pk), action='wagtail.edit').exists()

    def test_unmoderated_plan_saves_live(self, plan):
        action = ActionFactory.create(plan=plan, name='Published')

        save(h.make_contact_person(action), action, fields={'name': 'Changed'})

        assert live(action).name == 'Changed'
        assert not live(action).has_unpublished_changes

    def test_draft_keeps_earlier_draft_changes(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan, name='Published', lead_paragraph='Published lead')
        user = h.plan_admin_for(action)
        save(user, action, fields={'name': 'Drafted'})

        save(user, action, fields={'lead_paragraph': 'Drafted lead'})

        assert (draft(action).name, draft(action).lead_paragraph) == ('Drafted', 'Drafted lead')

    def test_outdated_action_is_skipped_and_the_others_saved(self, moderated_plan):
        stale = ActionFactory.create(plan=moderated_plan, name='Stale')
        fresh = ActionFactory.create(plan=moderated_plan, name='Fresh')
        user = h.make_superuser(moderated_plan)
        stale.refresh_from_db()
        stale_base = stale.version
        save(user, stale, fields={'name': 'Someone else'})

        result = save_action_changes(
            user,
            moderated_plan,
            [
                ActionChanges(stale.pk, stale_base, fields={'name': 'Mine'}),
                ActionChanges(fresh.pk, live(fresh).version, fields={'name': 'Mine too'}),
            ],
        )

        assert result.outdated_action_ids == [stale.pk]
        assert draft(stale).name == 'Someone else'
        assert draft(fresh).name == 'Mine too'

    def test_only_reviewers_can_change_an_action_in_review(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        editor = h.make_contact_person(action)
        action.save_revision()
        moderated_plan.features.moderation_workflow.start(action, editor)

        with pytest.raises(PermissionDenied):
            save(editor, action, fields={'name': 'By the editor'})
        save(h.make_moderator(action), action, fields={'name': 'By the moderator'})

        assert draft(action).name == 'By the moderator'

    def test_contact_person_of_another_action_is_rejected_for_the_whole_batch(self, moderated_plan):
        own = ActionFactory.create(plan=moderated_plan, name='Own')
        other = ActionFactory.create(plan=moderated_plan, name='Other')
        user = h.make_contact_person(own)

        with pytest.raises(PermissionDenied):
            save_action_changes(
                user,
                moderated_plan,
                [
                    ActionChanges(own.pk, live(own).version, fields={'name': 'Changed'}),
                    ActionChanges(other.pk, live(other).version, fields={'name': 'Changed'}),
                ],
            )

        assert not live(own).has_unpublished_changes
        assert Revision.objects.filter(object_id=str(own.pk)).count() == 0

    def test_task_of_another_action_is_rejected(self, moderated_plan):
        own = ActionFactory.create(plan=moderated_plan)
        other_task = ActionTaskFactory.create(action=ActionFactory.create(plan=moderated_plan))

        with pytest.raises(ValidationError):
            save(h.make_contact_person(own), own, tasks=[TaskChanges(task_id=other_task.pk, fields={'name': 'X'})])

    def test_admin_only_field_is_rejected_for_contact_persons(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)

        with pytest.raises(PermissionDenied):
            save(h.make_contact_person(action), action, fields={'internal_notes': 'Note'})

    def test_field_customization_is_enforced(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        BuiltInFieldCustomization.objects.create(
            plan=moderated_plan,
            content_type=ContentType.objects.get_for_model(Action),
            field_name='lead_paragraph',
            instances_editable_by=BuiltInFieldCustomization.EditableBy.PLAN_ADMINS,
        )

        with pytest.raises(ValidationError) as error:
            save(h.make_contact_person(action), action, fields={'lead_paragraph': 'Lead'})
        assert list(error.value.message_dict) == [f'{action.pk}.lead_paragraph']
        save(h.plan_admin_for(action), action, fields={'lead_paragraph': 'Lead'})
        assert draft(action).lead_paragraph == 'Lead'

    def test_field_customization_of_a_task_names_the_field(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        task = ActionTaskFactory.create(action=action)
        BuiltInFieldCustomization.objects.create(
            plan=moderated_plan,
            content_type=ContentType.objects.get_for_model(ActionTask),
            field_name='details',
            instances_editable_by=BuiltInFieldCustomization.EditableBy.PLAN_ADMINS,
        )

        with pytest.raises(ValidationError) as error:
            save(h.make_contact_person(action), action, tasks=[TaskChanges(task_id=task.pk, fields={'details': 'X'})])
        assert list(error.value.message_dict) == [f'{action.pk}.tasks.0.details']

    def test_editor_cannot_change_moderators(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        editor = h.make_contact_person(action)
        person = PersonFactory.create(organization=moderated_plan.organization)
        editor_person = action.contact_persons.get().person

        with pytest.raises(PermissionDenied):
            save(
                editor,
                action,
                contact_persons=[
                    ContactPersonChange(editor_person.pk, ActionContactPerson.Role.EDITOR),
                    ContactPersonChange(person.pk, ActionContactPerson.Role.MODERATOR),
                ],
            )

    def test_contact_persons_go_into_the_draft(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        ActionContactFactory.create(action=action, role=ActionContactPerson.Role.MODERATOR)
        person = PersonFactory.create(organization=moderated_plan.organization)
        kept = action.contact_persons.get()

        save(
            h.plan_admin_for(action),
            action,
            contact_persons=[
                ContactPersonChange(kept.person_id, ActionContactPerson.Role.EDITOR),
                ContactPersonChange(person.pk, ActionContactPerson.Role.MODERATOR),
            ],
        )

        assert list(live(action).contact_persons.values_list('person_id', 'role')) == [
            (kept.person_id, ActionContactPerson.Role.MODERATOR),
        ]
        assert [(c.person_id, c.role) for c in draft(action).contact_persons.all()] == [
            (kept.person_id, ActionContactPerson.Role.EDITOR),
            (person.pk, ActionContactPerson.Role.MODERATOR),
        ]

    @pytest.mark.parametrize('field', ['identifier', 'official_name'])
    def test_locked_actions_keep_their_identifier_and_official_name(self, plan, field):
        plan.actions_locked = True
        plan.save()
        action = ActionFactory.create(plan=plan)

        with pytest.raises(ValidationError):
            save(h.plan_admin_for(action), action, fields={field: 'New'})

    def test_an_organization_no_longer_in_the_plan_cannot_be_kept(self, plan):
        action = ActionFactory.create(plan=plan)
        outsider = OrganizationFactory.create()
        ActionResponsiblePartyFactory.create(action=action, organization=outsider, role=None)

        with pytest.raises(ValidationError):
            save(
                h.plan_admin_for(action),
                action,
                responsible_parties=[
                    ResponsiblePartyChange(outsider.pk, None),
                    ResponsiblePartyChange(plan.organization.pk, None),
                ],
            )


class TestSameAsTheForm:
    def test_name_and_categories(self, client, moderated_plan):
        theme = CategoryTypeFactory.create(
            plan=moderated_plan, identifier='theme', usable_for_actions=True, editable_for_actions=True
        )
        transport = CategoryFactory.create(type=theme)
        action = ActionFactory.create(plan=moderated_plan, name='Published')
        user = h.plan_admin_for(action)
        base = action.latest_revision_id
        base_content = live(action).serializable_data()
        base_content['i18n'] = base_content['i18n'] or {}

        h.post_edit(client, user, action, name='Drafted', categories_theme=[transport.pk])
        form_content = latest_content(action)
        Action.objects.filter(pk=action.pk).update(has_unpublished_changes=False, latest_revision=base)
        save_action_changes(
            user,
            moderated_plan,
            [ActionChanges(action.pk, UNCHANGED, fields={'name': 'Drafted'}, category_ids={theme.pk: [transport.pk]})],
        )
        layer_content = latest_content(action)

        changed = {'name', 'categories'}
        assert {k: layer_content[k] for k in changed} == {k: form_content[k] for k in changed}
        volatile = {'latest_revision', 'updated_at', 'version', 'has_unpublished_changes'}
        unchanged = base_content.keys() - changed - volatile
        assert {k: layer_content[k] for k in unchanged} == {k: base_content[k] for k in unchanged}


class TestTasks:
    def test_action_and_tasks_make_one_revision(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        changed = ActionTaskFactory.create(action=action, name='Old task')
        removed = ActionTaskFactory.create(action=action, name='Removed task')
        user = h.plan_admin_for(action)

        save(
            user,
            action,
            fields={'name': 'Drafted'},
            tasks=[
                TaskChanges(task_id=changed.pk, fields={'name': 'Changed task'}),
                TaskChanges(fields={'name': 'New task', 'is_continuous': True}),
            ],
            deleted_task_ids=[removed.pk],
        )

        assert Revision.objects.filter(object_id=str(action.pk)).count() == 1
        assert sorted(t.name for t in draft(action).tasks.all()) == ['Changed task', 'New task']
        assert sorted(ActionTask.objects.filter(action=action).values_list('name', flat=True)) == ['Old task', 'Removed task']

        publish(action, user)

        assert sorted(ActionTask.objects.filter(action=action).values_list('name', flat=True)) == ['Changed task', 'New task']

    def test_task_name_keeps_its_translations(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        task = ActionTaskFactory.create(action=action, name='Task', name_fi='Tehtävä')
        user = h.plan_admin_for(action)

        save(user, action, tasks=[TaskChanges(task_id=task.pk, fields={'name': 'Renamed'})])

        drafted = next(t for t in draft(action).tasks.all() if t.pk == task.pk)
        assert (drafted.name, getattr(drafted, 'name_fi')) == ('Renamed', 'Tehtävä')  # noqa: B009
        publish(action, user)
        task.refresh_from_db()
        assert (task.name, getattr(task, 'name_fi')) == ('Renamed', 'Tehtävä')  # noqa: B009

    def test_invalid_task_is_rejected(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)

        with pytest.raises(ValidationError):
            save(h.plan_admin_for(action), action, tasks=[TaskChanges(fields={'name': 'No due date'})])

    def test_task_assignees_need_the_feature(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        task = ActionTaskFactory.create(action=action)
        person = PersonFactory.create(organization=moderated_plan.organization)

        with pytest.raises(ValidationError):
            save(h.plan_admin_for(action), action, tasks=[TaskChanges(task_id=task.pk, contact_person_ids=[person.pk])])


class TestAttributes:
    @pytest.mark.parametrize(
        ('fmt', 'first', 'second', 'cleared'),
        [
            (Format.TEXT, {'text': 'One'}, {'text': 'Two'}, {'text': ''}),
            (Format.RICH_TEXT, {'text': '<p>One</p>'}, {'text': '<p>Two</p>'}, {'text': ''}),
            (Format.NUMERIC, {'value': 1.0}, {'value': 2.5}, {'value': None}),
        ],
    )
    def test_set_change_and_clear(self, moderated_plan, fmt, first, second, cleared):
        attribute_type = action_attribute_type(moderated_plan, fmt)
        action = ActionFactory.create(plan=moderated_plan)
        user = h.plan_admin_for(action)

        for change in (first, second, cleared):
            save(user, action, attributes=[AttributeChange(attribute_type.pk, **change)])
        publish(action, user)

        assert not stored(attribute_type, action).exists()

    @pytest.mark.parametrize('fmt', [Format.ORDERED_CHOICE, Format.UNORDERED_CHOICE])
    def test_choice_is_published(self, moderated_plan, fmt):
        attribute_type = action_attribute_type(moderated_plan, fmt)
        option = AttributeTypeChoiceOptionFactory.create(type=attribute_type)
        action = ActionFactory.create(plan=moderated_plan)
        user = h.plan_admin_for(action)

        save(user, action, attributes=[AttributeChange(attribute_type.pk, choice_id=option.pk)])
        assert not stored(attribute_type, action).exists()
        publish(action, user)

        assert stored(attribute_type, action).get().choice == option

    def test_archived_choice_is_rejected(self, moderated_plan):
        attribute_type = action_attribute_type(moderated_plan, Format.ORDERED_CHOICE)
        option = AttributeTypeChoiceOptionFactory.create(type=attribute_type, is_active=False)
        action = ActionFactory.create(plan=moderated_plan)

        with pytest.raises(ValidationError):
            save(h.plan_admin_for(action), action, attributes=[AttributeChange(attribute_type.pk, choice_id=option.pk)])

    def test_choice_change_keeps_the_text(self, moderated_plan):
        attribute_type = action_attribute_type(moderated_plan, Format.OPTIONAL_CHOICE_WITH_TEXT)
        first, second = AttributeTypeChoiceOptionFactory.create_batch(2, type=attribute_type)
        action = ActionFactory.create(plan=moderated_plan)
        user = h.plan_admin_for(action)

        save(user, action, attributes=[AttributeChange(attribute_type.pk, choice_id=first.pk, text=WHY)])
        save(user, action, attributes=[AttributeChange(attribute_type.pk, choice_id=second.pk)])
        publish(action, user)

        attribute = stored(attribute_type, action).get()
        assert (attribute.choice, attribute.text) == (second, WHY)

    def test_category_choice_is_published(self, moderated_plan):
        category_type = CategoryTypeFactory.create(plan=moderated_plan)
        category = CategoryFactory.create(type=category_type)
        attribute_type = action_attribute_type(moderated_plan, Format.CATEGORY_CHOICE, attribute_category_type=category_type)
        action = ActionFactory.create(plan=moderated_plan)
        user = h.plan_admin_for(action)

        save(user, action, attributes=[AttributeChange(attribute_type.pk, category_ids=[category.pk])])
        publish(action, user)

        assert list(stored(attribute_type, action).get().categories.all()) == [category]

    def test_other_draft_values_survive(self, moderated_plan):
        mine = action_attribute_type(moderated_plan, Format.TEXT)
        theirs = action_attribute_type(moderated_plan, Format.TEXT)
        action = ActionFactory.create(plan=moderated_plan)
        save(h.plan_admin_for(action), action, attributes=[AttributeChange(theirs.pk, text='Theirs')])

        save(h.make_superuser(moderated_plan), action, attributes=[AttributeChange(mine.pk, text='Mine')])

        draft_attributes = draft(action).draft_attributes
        assert draft_attributes is not None
        values = {
            at: draft_attributes.get_value_for_attribute_type(AttributeTypeWrapper.from_model_instance(at))
            for at in (mine, theirs)
        }
        assert [v.text_vals['text'] for v in values.values()] == ['Mine', 'Theirs']  # type: ignore[attr-defined]

    def test_clearing_keeps_the_translations(self, moderated_plan):
        attribute_type = action_attribute_type(moderated_plan, Format.TEXT, primary_language='en', other_languages=['fi'])
        action = ActionFactory.create(plan=moderated_plan)
        AttributeTextFactory.create(type=attribute_type, content_object=action, text='Text', text_fi='Teksti')
        user = h.plan_admin_for(action)

        save(user, action, attributes=[AttributeChange(attribute_type.pk, text='')])
        publish(action, user)

        attribute = stored(attribute_type, action).get()
        assert (attribute.text, attribute.text_fi) == ('', 'Teksti')

    def test_type_the_user_cannot_edit_is_rejected(self, moderated_plan):
        attribute_type = action_attribute_type(
            moderated_plan, Format.TEXT, instances_editable_by=AttributeType.EditableBy.PLAN_ADMINS
        )
        action = ActionFactory.create(plan=moderated_plan)

        with pytest.raises(ValidationError) as error:
            save(h.make_contact_person(action), action, attributes=[AttributeChange(attribute_type.pk, text='No')])
        assert list(error.value.message_dict) == [f'{action.pk}.attribute.{attribute_type.pk}']

    def test_comparison_view_shows_a_table_made_draft(self, client, moderated_plan):
        attribute_type = action_attribute_type(moderated_plan, Format.TEXT)
        action = ActionFactory.create(plan=moderated_plan)
        user = h.plan_admin_for(action)
        save(user, action, fields={'name': 'Drafted'}, attributes=[AttributeChange(attribute_type.pk, text='Drafted')])

        client.force_login(user)
        response = client.get(h.compare_url(action, 'live', 'latest'))

        assert response.status_code == 200
        assert 'Drafted' in response.content.decode()


def test_report_export_shows_a_table_draft_only_after_publishing(moderated_plan):
    action = ActionFactory.create(plan=moderated_plan, name='Live')
    admin = h.plan_admin_for(action)
    report = ReportFactory.create(type=ReportTypeFactory.create(plan=moderated_plan))

    def exported_name() -> str:
        versions = report.get_live_versions(action_ids=[action.pk], user=admin).actions
        return versions[0].field_dict['name']

    save(admin, action, fields={'name': 'Draft'})
    assert exported_name() == 'Live'

    publish(action, admin)
    assert exported_name() == 'Draft'


class TestRichText:
    UNSAFE = '<p>Kept<img src="x" onerror="alert(1)"/> <a href="javascript:alert(2)">link</a></p>'

    def assert_cleaned(self, html: str | None) -> None:
        assert html is not None
        assert 'Kept' in html
        assert 'onerror' not in html
        assert 'javascript:' not in html

    def test_the_description_is_saved_as_the_editor_would_save_it(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)

        save(h.plan_admin_for(action), action, fields={'description': self.UNSAFE})

        self.assert_cleaned(draft(action).description)

    def test_task_details_are_saved_as_the_editor_would_save_them(self, moderated_plan):
        action = ActionFactory.create(plan=moderated_plan)
        task = ActionTaskFactory.create(action=action)

        save(h.plan_admin_for(action), action, tasks=[TaskChanges(task_id=task.pk, fields={'details': self.UNSAFE})])

        [saved] = draft(action).tasks.all()
        self.assert_cleaned(saved.details)

    def test_rich_text_attributes_are_saved_as_the_editor_would_save_them(self, moderated_plan):
        attribute_type = action_attribute_type(moderated_plan, Format.RICH_TEXT)
        action = ActionFactory.create(plan=moderated_plan)
        user = h.plan_admin_for(action)

        save(user, action, attributes=[AttributeChange(attribute_type.pk, text=self.UNSAFE)])
        publish(action, user)

        self.assert_cleaned(stored(attribute_type, action).get().text)
