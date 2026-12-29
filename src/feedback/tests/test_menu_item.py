"""The "User feedback" menu item has a red dot when there is feedback to process."""

from __future__ import annotations

import pytest

from actions.tests.factories import PlanFactory
from feedback.tests.factories import UserFeedbackFactory
from feedback.wagtail_admin import UserFeedbackViewSet

pytestmark = pytest.mark.django_db

ATTENTION_CLASS = 'sidebar-menu-item__link--attention'


@pytest.fixture
def menu_item():
    return UserFeedbackViewSet().get_menu_item()


@pytest.fixture
def has_dot(rf, menu_item):
    def check(user) -> bool:
        request = rf.get('/admin/')
        request.user = user
        assert menu_item.is_shown(request)
        component = menu_item.render_component(request)
        has_class = ATTENTION_CLASS in component.classname.split()
        # Screen readers get the same information
        assert ('aria-label' in component.attrs) == has_class
        return has_class

    return check


def test_dot_follows_unprocessed_feedback(plan, plan_admin_user, has_dot):
    assert not has_dot(plan_admin_user)

    feedback = UserFeedbackFactory.create(plan=plan)
    UserFeedbackFactory.create(plan=plan, is_processed=True)
    assert has_dot(plan_admin_user)

    feedback.is_processed = True
    feedback.save()
    assert not has_dot(plan_admin_user)


@pytest.mark.usefixtures('plan')
def test_no_dot_for_feedback_of_another_plan(plan_admin_user, has_dot):
    UserFeedbackFactory.create(plan=PlanFactory.create())
    assert not has_dot(plan_admin_user)


def test_no_dot_for_users_who_cannot_process_feedback(plan, action_contact_person_user, has_dot):
    UserFeedbackFactory.create(plan=plan)
    assert not has_dot(action_contact_person_user)
