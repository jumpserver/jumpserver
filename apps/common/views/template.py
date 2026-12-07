import logging
import os
from collections.abc import Mapping
from hashlib import sha256
from typing import cast

from django.conf import settings
from django.http import HttpRequest
from django.template import Context
from django.template import Engine, Template, TemplateSyntaxError
from django.template.base import DebugLexer, TokenType
from django.template.loader import render_to_string
from django.templatetags.i18n import BlockTranslateNode, TranslateNode
from django.utils._os import safe_join
from django.utils.safestring import mark_safe

logger = logging.getLogger(__name__)


def _translated_template_literal(value: str) -> str:
    """Keep translation text containing template delimiters literal at delivery."""
    if not any(marker in value for marker in ('{{', '{%', '{#')):
        return value
    name = 'translation_' + sha256(value.encode('utf-8')).hexdigest()[:16]
    while '{% endverbatim ' + name + ' %}' in value:
        name += '_'
    return '{% verbatim ' + name + ' %}' + value + '{% endverbatim ' + name + ' %}'


def _localize_template_translation(fragment: str) -> str:
    engine = Engine(libraries={'i18n': 'django.templatetags.i18n'})
    template = engine.from_string('{% load i18n %}' + fragment)
    node = cast(TranslateNode | BlockTranslateNode, template.nodelist[-1])
    # Runtime-dependent translations cannot be resolved while opening an
    # editor. Fail closed instead of silently choosing a plural/variable value.
    if getattr(node, 'asvar', None) or (
        node.message_context and getattr(node.message_context.var, 'lookups', None) is not None
    ):
        raise TemplateSyntaxError('Runtime-dependent template translations are not editable')
    if isinstance(node, TranslateNode):
        if node.filter_expression.var.lookups is not None or node.filter_expression.filters:
            raise TemplateSyntaxError('Runtime-dependent template translations are not editable')
        return _translated_template_literal(template.render(Context()))
    if not isinstance(node, BlockTranslateNode) or node.plural or node.counter or node.extra_context:
        raise TemplateSyntaxError('Runtime-dependent template translations are not editable')

    variables = {}
    placeholders = {}
    prefix = 'jmstranslatedvariable'
    while prefix in fragment:
        prefix += 'x'
    for token in DebugLexer(fragment).tokenize():
        if token.token_type != TokenType.VAR or token.contents in variables:
            continue
        marker = f'{prefix}{len(variables)}end'
        variables[token.contents] = mark_safe(marker)
        placeholders[marker] = fragment[slice(*cast(tuple[int, int], token.position))]
    localized = template.render(Context(variables))
    # Protect literal segments separately so only the original runtime
    # variables remain active, even if translated text includes {{ or {%.
    segments = [(localized, False)]
    for marker, expression in placeholders.items():
        updated = []
        for text, runtime in segments:
            if runtime:
                updated.append((text, True))
                continue
            parts = text.split(marker)
            for index, part in enumerate(parts):
                if index:
                    updated.append((expression, True))
                updated.append((part, False))
        segments = updated
    return ''.join(text if runtime else _translated_template_literal(text) for text, runtime in segments)


def get_builtin_template(template_name: str) -> Template:
    """Resolve the shipped template even if a loader searches data/template first."""
    engine = Engine.get_default()
    override_path = _get_data_template_path(template_name)
    skip = [
        origin for loader in engine.template_loaders
        for origin in loader.get_template_sources(template_name)
        if origin.name == override_path
    ]
    template, _ = engine.find_template(template_name, skip=skip)
    return template


def get_template_editable_source(template_name: str) -> str:
    """Localize a built-in template without executing its runtime control flow.

    The editor saves through the restricted template engine, which deliberately
    has no i18n library. Resolve only literal translation tags here, while
    leaving variables, filters, loops and conditions untouched. Loading never
    writes a custom template or evaluates a user's runtime data.
    """
    source = get_builtin_template(template_name).source
    tokens = DebugLexer(source).tokenize()
    replacements = []
    index = 0
    in_comment = False
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.token_type != TokenType.BLOCK:
            continue
        words = token.split_contents()
        tag = words[0]
        if tag == 'comment':
            in_comment = True
        elif tag == 'endcomment':
            in_comment = False
        if in_comment:
            continue
        start, end = cast(tuple[int, int], token.position)
        if words == ['load', 'i18n']:
            replacements.append((start, end, ''))
        elif tag in ('trans', 'translate'):
            replacements.append((start, end, _localize_template_translation(source[start:end])))
        elif tag in ('blocktrans', 'blocktranslate'):
            end_tag = 'end' + tag
            while index < len(tokens):
                closing = tokens[index]
                index += 1
                if closing.token_type == TokenType.BLOCK and closing.contents == end_tag:
                    end = cast(tuple[int, int], closing.position)[1]
                    break
            replacements.append((start, end, _localize_template_translation(source[start:end])))
    for start, end, replacement in reversed(replacements):
        source = source[:start] + replacement + source[end:]
    # Unsupported library tags must not become an unusable editable draft.
    Engine(debug=False, libraries={}, builtins=[]).from_string(source)
    return source


def safe_render_to_string(
        template_name: str | os.PathLike[str], context: Mapping[str, object] | None = None,
        request: HttpRequest | None = None, using: str | None = None,
) -> str:
    with open(template_name, encoding="utf-8") as f:
        template_code = f.read()
    return safe_render_template_string(template_code, context)


def safe_render_template_string(template_code: str, context: Mapping[str, object] | None = None) -> str:
    # Preview and delivery use the same engine. Preview never writes a draft
    # template to the live path just to render it.
    safe_engine = Engine(debug=False, libraries={}, builtins=[])
    try:
        template = safe_engine.from_string(template_code)
    except TemplateSyntaxError as e:
        logger.error(e)
        return template_code
    return template.render(Context(context or {}))


def _get_data_template_path(template_name: str) -> str:
    # 保存到 data/template/<原路径>.html
    # 例如 template_name users/_msg_x.html -> data/template/users/_msg_x.html
    rel_path = template_name.replace('/', os.sep)
    return safe_join(settings.DATA_DIR, 'template', rel_path)


def _get_edit_template_path(template_name: str) -> str:
    return _get_data_template_path(template_name) + '.edit'


def custom_render_to_string(
        template_name: str, context: Mapping[str, object] | None = None,
        request: HttpRequest | None = None, using: str | None = None,
) -> str:
    # 如果自定的义模板存在，则使用自定义模板，否则使用系统模板
    custom_template = _get_data_template_path(template_name)
    if os.path.exists(custom_template):
        template = safe_render_to_string(custom_template, context=context, request=request, using=using)
    else:
        template = render_to_string(template_name, context=context, request=request, using=using)
    return template
