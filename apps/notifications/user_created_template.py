"""Read-only legacy settings compatibility for the user-created template.

Delivery retains historical greeting and body settings. The common template
editor updates the effective body and, only for this template, its mail subject.
"""
import os
import re
import tempfile
from collections import defaultdict
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from string import Formatter

from django.db import transaction
from django.template import Context, Engine, TemplateSyntaxError
from django.template.base import DebugLexer, FilterExpression, Parser, TokenType
from django.utils.html import escape
from django.utils.translation import gettext as _, override
from rest_framework.exceptions import ValidationError

from common.const import Language
from common.utils import format_email_subject
from common.utils.lock import DistributedLock
from common.views.template import (
    _get_data_template_path, _get_edit_template_path,
    get_builtin_template, safe_render_template_string,
)
from jumpserver.conf import Config
from settings.email_settings import get_email_settings
from settings.models import Setting


USER_CREATED_TEMPLATE = 'users/_msg_user_created.html'
USER_CREATED_SUBJECT_MSGID = 'User created successfully'
USER_CREATED_FIELDS = (
    'EMAIL_CUSTOM_USER_CREATED_SUBJECT',
    'EMAIL_CUSTOM_USER_CREATED_HONORIFIC',
    'EMAIL_CUSTOM_USER_CREATED_BODY',
)
USER_CREATED_LEGACY_TEMPLATE = 'users/_msg_user_created_legacy.html'
USER_CREATED_LEGACY_FIELDS = dict(zip(('honorific', 'content'), USER_CREATED_FIELDS[1:]))
USER_CREATED_USER_FIELDS = ('name', 'username', 'email')


def user_created_template_lock():
    return DistributedLock('settings-user-created-template', reentrant=True)


def _customized_legacy_fields(values, names=USER_CREATED_FIELDS):
    actual = {name: str(values[name]) for name in names}
    unmatched = {
        name for name in names
        if actual[name] != str(Config.defaults[name])
    }
    subject = USER_CREATED_FIELDS[0]
    if actual.get(subject) in ('Create account successfully', USER_CREATED_SUBJECT_MSGID):
        unmatched.discard(subject)
    # An earlier Korean catalog shipped this unrelated text as the stock body.
    body = USER_CREATED_LEGACY_FIELDS['content']
    if actual.get(body) == 'JumpServer 오픈소스 방화벽':
        unmatched.discard(body)
    # Older forms also persisted unchanged, translated defaults. Compare with
    # every builtin language so the status does not depend on the editor's locale.
    for language in Language.values:
        if not unmatched:
            break
        with override(language):
            unmatched = {
                name for name in unmatched
                if actual[name] != str(Config.defaults[name])
            }
            if actual.get(subject) == _('Create account successfully'):
                unmatched.discard(subject)
    return unmatched


def get_user_created_subject(value=USER_CREATED_SUBJECT_MSGID):
    """Resolve stock subjects in the active language, preserving custom format strings."""
    field = USER_CREATED_FIELDS[0]
    if _customized_legacy_fields({field: value}, (field,)):
        return str(value)
    return str(Config.defaults[field])


def is_user_created_template_customized(values=None):
    if Path(_get_data_template_path(USER_CREATED_TEMPLATE)).is_file():
        return True
    if values is None:
        values = get_email_settings(USER_CREATED_FIELDS)
    return bool(_customized_legacy_fields(values))


def get_user_created_effective_content(values=None):
    """Read the effective body, preserving legacy-only customizations in memory."""
    if values is None:
        values = get_email_settings(USER_CREATED_FIELDS)
    effective = Path(_get_data_template_path(USER_CREATED_TEMPLATE))
    if effective.exists():
        return effective.read_text(encoding='utf-8')
    return get_user_created_default_content(values)


def get_user_created_default_content(values):
    """Reset removes the override files but preserves legacy greeting and body settings."""
    template = USER_CREATED_TEMPLATE
    if _customized_legacy_fields(values, USER_CREATED_FIELDS[1:]):
        template = USER_CREATED_LEGACY_TEMPLATE
    names = USER_CREATED_USER_FIELDS + (
        'subject', 'rest_password_url', 'rest_password_token', 'forget_password_url',
    )
    context = {name: '{{ ' + name + ' }}' for name in names}
    context.update(honorific='{{ honorific }}', content='{{ content | safe }}')
    return get_builtin_template(template).render(Context(context))


def _legacy_template_references(content):
    references = set()
    parser = Parser([], builtins=Engine(debug=False, libraries={}, builtins=[]).template_builtins)
    for token in DebugLexer(content).tokenize():
        if token.token_type == TokenType.VAR:
            expressions = [token.contents]
        elif token.token_type == TokenType.BLOCK:
            expressions = token.split_contents()[1:]
        else:
            continue
        for expression in expressions:
            if '=' in expression and not expression.startswith(('"', "'")):
                expression = expression.split('=', 1)[1]
            try:
                compiled = FilterExpression(expression, parser)
            except TemplateSyntaxError:
                continue
            variables = [compiled.var]
            for _, arguments in compiled.filters:
                variables.extend(value for is_variable, value in arguments if is_variable)
            for variable in variables:
                lookups = getattr(variable, 'lookups', None)
                if lookups and lookups[0] in USER_CREATED_LEGACY_FIELDS:
                    references.add(lookups[0])
    return references


def _protected_literal(value):
    if '{' not in value and '}' not in value:
        return value
    marker = 'legacy_' + sha256(value.encode('utf-8')).hexdigest()[:16]
    while '{% endverbatim ' + marker + ' %}' in value:
        marker += '_'
    return '{% verbatim ' + marker + ' %}' + value + '{% endverbatim ' + marker + ' %}'


def _inline_legacy_fragment(value, safe):
    result = []
    literals = []
    for literal, name, spec, conversion in Formatter().parse(str(value)):
        literals.append(literal)
        if name is None:
            continue
        if spec or conversion not in (None, 's') or name not in USER_CREATED_USER_FIELDS:
            # Complex historical formatting keeps its original compatibility
            # variable and is evaluated at delivery, never guessed or rewritten.
            return None
        literal = ''.join(literals)
        result.append(_protected_literal(literal if safe else str(escape(literal))))
        literals.clear()
        result.append('{{ ' + name + (' | safe' if safe else ' | force_escape') + ' }}')
    literal = ''.join(literals)
    result.append(_protected_literal(literal if safe else str(escape(literal))))
    return ''.join(result)


def inline_user_created_legacy_content(content, values=None):
    if values is None:
        values = get_email_settings(USER_CREATED_FIELDS)
    replacements = []
    autoescape = [True]
    for token in DebugLexer(content).tokenize():
        if token.token_type == TokenType.BLOCK:
            words = token.split_contents()
            if words[:1] == ['autoescape']:
                autoescape.append(words[1:2] != ['off'])
            elif words[:1] == ['endautoescape'] and len(autoescape) > 1:
                autoescape.pop()
        if token.token_type != TokenType.VAR:
            continue
        match = re.fullmatch(r'\s*(honorific|content)\s*(?:\|\s*(safe|escape|force_escape)\s*)?', token.contents)
        if not match:
            continue
        name, filter_name = match.groups()
        safe = filter_name == 'safe' or (not autoescape[-1] and filter_name not in ('escape', 'force_escape'))
        try:
            replacement = _inline_legacy_fragment(values[USER_CREATED_LEGACY_FIELDS[name]], safe)
        except ValueError:
            # Leave malformed legacy format strings untouched until a render
            # actually uses them; unrelated fields must never break editing.
            replacement = None
        if replacement is not None:
            replacements.append((*token.position, replacement))
    for start, end, replacement in reversed(replacements):
        content = content[:start] + replacement + content[end:]
    return content


def render_user_created_message(user, links, changes=None, values=None):
    changes = changes or {}
    if values is None:
        values = get_email_settings(USER_CREATED_FIELDS)
    user = defaultdict(str, **user)
    body = changes.get('template_content')
    if body is None:
        body = get_user_created_effective_content(values)
    context = {**user, **links}
    raw_subject = changes.get('subject', values[USER_CREATED_FIELDS[0]])
    try:
        context['subject'] = get_user_created_subject(raw_subject).format_map(user)
        for name in _legacy_template_references(body):
            context[name] = str(values[USER_CREATED_LEGACY_FIELDS[name]]).format_map(user)
    except (ValueError, KeyError, IndexError, AttributeError):
        raise ValidationError(_('Invalid user placeholder syntax'))
    return {'subject': context['subject'], 'message': safe_render_template_string(body, context)}


def _replace_file(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.template-', delete=False) as f:
            temporary = f.name
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def _template_files_change(content, render_html, editor_format, *, reset=False):
    if content is None and not reset:
        yield
        return
    contents = {
        Path(_get_data_template_path(USER_CREATED_TEMPLATE)): render_html,
        Path(_get_edit_template_path(USER_CREATED_TEMPLATE)): content,
        Path(_get_edit_template_path(USER_CREATED_TEMPLATE) + '.format'): editor_format,
    }
    paths = list(contents)
    before = {path: path.read_bytes() if path.exists() else None for path in paths}
    replaced = []
    try:
        for path in paths:
            if reset:
                if before[path] is None:
                    continue
                path.unlink()
            else:
                _replace_file(path, contents[path].encode('utf-8'))
            replaced.append(path)
        yield
    except Exception:
        for path in reversed(replaced):
            if before[path] is None:
                path.unlink(missing_ok=True)
            else:
                _replace_file(path, before[path])
        raise


def save_user_created_template_content(content=None, render_html=None, subject=None, editor_format=None, *, reset=False):
    # The generic editor saves its source separately from effective HTML. Never
    # rewrite historical settings when only the template body is edited.
    with user_created_template_lock():
        if reset:
            field = USER_CREATED_FIELDS[0]
            values = get_email_settings((field,))
            # Store the untranslated default, so each recipient sees their own language.
            if _customized_legacy_fields(values, (field,)):
                subject = USER_CREATED_SUBJECT_MSGID
        with _template_files_change(content, render_html, editor_format, reset=reset):
            committed = []
            try:
                with transaction.atomic():
                    transaction.on_commit(lambda: committed.append(True))
                    if subject is not None:
                        Setting.update_or_create(
                            name=USER_CREATED_FIELDS[0], value=subject,
                            encrypted=False, category='email_content',
                        )
            except Exception:
                if not committed:
                    raise
        return is_user_created_template_customized()


def preview_user_created_template(changes):
    user = dict(username='john', name='John', email='john@example.com')
    # Fixed sample links/tokens only: preview must never issue a real reset token
    # or access a real user record just to generate display data.
    links = dict(
        rest_password_url='https://jumpserver.example.invalid/core/auth/password/reset/',
        rest_password_token='preview-token',
        forget_password_url='https://jumpserver.example.invalid/core/auth/password/forgot/',
    )
    rendered = render_user_created_message(user, links, changes)
    prefix = get_email_settings(('EMAIL_SUBJECT_PREFIX',))['EMAIL_SUBJECT_PREFIX'] or ''
    return {**rendered, 'subject': format_email_subject(rendered['subject'], prefix)}
