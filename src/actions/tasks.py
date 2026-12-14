from django.core import management

from celery import shared_task

from search.backends import abort_open_rebuilds


@shared_task
def update_action_status():
    management.call_command('update_action_status')


@shared_task
def update_index():
    # Actually this is not specific to the `actions` app, so maybe should be in a different file
    try:
        management.call_command('update_index')
    except BaseException as exc:
        # The command leaves the transaction of an interrupted rebuild open
        abort_open_rebuilds(exc)
        raise
