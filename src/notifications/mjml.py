from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from django.utils.formats import date_format
from django.utils.translation import get_language
from django.utils.translation.trans_real import DjangoTranslation

from jinja2 import FileSystemLoader, StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from content.terms import Concept, default_term, render_term_tokens

if TYPE_CHECKING:
    from collections.abc import Callable

    from actions.models.plan import Plan
    from content.terms import TermForms

logger = logging.getLogger(__name__)


MJML_CMD = [
    str(Path(settings.BASE_DIR) / 'node_modules' / '.bin' / 'mjml'),
    '-c',
    'ignoreIncludes=true',
    '--config.validationLevel',
    'strict',
    '-i',
    '-s',
]


def make_jinja_environment(plan: Plan | None = None, concept: Concept = Concept.ACTION):
    """
    Return the environment for rendering email templates in the active language.

    Term placeholders (`[[T]]`, `[[T:pl]]`) in translated messages are filled in with `plan`'s term
    for `concept`, or with the default term if there is no plan. They are filled in before the
    message's variables, so a placeholder in an action name, say, stays as it is.
    """
    language = get_language()
    term: TermForms = plan.get_term(concept, language) if plan is not None else default_term(concept, language)
    # The messages go into MJML markup, which does not escape them
    term = term.html_escaped()
    loader = FileSystemLoader(Path(__file__).parent / 'mjml-templates')
    env = SandboxedEnvironment(
        trim_blocks=True,
        lstrip_blocks=True,
        undefined=StrictUndefined,
        loader=loader,
        extensions=[
            'jinja2.ext.i18n',
        ],
    )
    # In order to use gettext and related functions, we need to install them ourselves
    trans = DjangoTranslation(language, 'notifications')
    env.install_gettext_callables(  # type: ignore[attr-defined]
        gettext=_with_term(trans.gettext, term),
        ngettext=_with_term(trans.ngettext, term),
        newstyle=True,
    )
    env.filters['format_date'] = date_format  # automatically takes active language into account
    return env


def _with_term[**P](func: Callable[P, str], term: TermForms) -> Callable[P, str]:
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> str:
        return render_term_tokens(func(*args, **kwargs), term)

    return wrapper


def render_mjml(mjml_in, dump=None):
    try:
        p = subprocess.run(  # noqa: S603
            MJML_CMD,
            input=mjml_in,
            capture_output=True,
            encoding='utf8',
            check=True,
        )
    except subprocess.CalledProcessError as e:
        logger.error(e.stderr)
        raise

    if dump:
        for idx, line in enumerate(mjml_in.splitlines()):
            print('%d. %s' % (idx, line))
        with Path(f'{dump}.mjml').open('w', encoding='utf8') as f:
            f.write(mjml_in)
        with Path(f'{dump}.html').open('w', encoding='utf8') as f:
            f.write(p.stdout)

    if p.stderr:
        logger.warning('Warnings from MJML:\n%s' % p.stderr)

    return p.stdout


def render_mjml_from_template(template_name, context, dump=None, plan: Plan | None = None):
    env = make_jinja_environment(plan)
    template = env.get_template('%s.mjml' % template_name)
    return render_mjml(template.render(context), dump=dump)
