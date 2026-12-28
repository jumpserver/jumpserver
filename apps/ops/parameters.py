"""Job parameters: typed definitions, validation of run values, secrets and masking.

A parameter is a `Variable` of a job (or of a command/playbook template). Run values
are validated here on the server for every way a job starts (API runs, run on save,
scheduled runs, retries), whatever the browser checked.

Values stay literal data: names get the `jms_` prefix (so they can never be
`ansible_*`), and the runner escapes Jinja delimiters in them.

Secret parameters never appear in clear in `JobExecution.parameters`: they hold
`SECRET_MASK` there, and the values live encrypted in `secret_parameters` until the
run finishes. Known secret values are replaced in the run log, the per-host results
and the summary.
"""
import json
import re
import sys
import threading
from contextlib import contextmanager
from typing import Any, Iterable, Iterator

from django.utils.translation import gettext as _

from ops.const import FieldType

__all__ = [
    'SECRET_MASK', 'PREFIX', 'ParameterError', 'parse_options', 'typed_default', 'coerce_value',
    'check_definition', 'check_var_name', 'resolve_run_parameters', 'secret_names_to_ask',
    'prefixed', 'unprefixed', 'SecretMasker', 'render_arg_value', 'masking_output',
]

SECRET_MASK = '******'
PREFIX = 'jms_'

TEXT_MAX_LENGTH = 1024
TEXTAREA_MAX_LENGTH = 65536
SECRET_MAX_LENGTH = 4096
PATTERN_MAX_LENGTH = 256
# Regular expressions only run on short inputs, so a bad pattern cannot stall a run.
PATTERN_INPUT_MAX_LENGTH = 4096
OPTIONS_MAX = 200
NUMBER_LIMIT = 10 ** 15
# Masking very short secrets would also mask ordinary words in the output.
MASK_MIN_LENGTH = 4
# Lines of multi-line secrets are masked on their own when at least this long.
MASK_LINE_MIN_LENGTH = 8

VAR_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
TRUE_WORDS = {'true', '1', 'yes', 'on'}
FALSE_WORDS = {'false', '0', 'no', 'off', ''}


class ParameterError(ValueError):
    """`args[0]` is a message, or a dict of messages by parameter name."""

    def __str__(self) -> str:
        detail = self.args[0] if self.args else ''
        if isinstance(detail, dict):
            return '; '.join(str(message) for message in detail.values())
        return str(detail)


def prefixed(name: str) -> str:
    return name if name.startswith(PREFIX) else PREFIX + name


def unprefixed(name: str) -> str:
    return name[len(PREFIX):] if name.startswith(PREFIX) else name


def check_var_name(name: str) -> str:
    """Names of new parameters: identifiers, never Ansible's own variables."""
    name = (name or '').strip()
    if not VAR_NAME_RE.match(name):
        raise ParameterError(_('Use letters, digits and underscores, starting with a letter or underscore'))
    if unprefixed(name).lower().startswith('ansible_'):
        raise ParameterError(_('Names starting with ansible_ are reserved by Ansible'))
    return name


def parse_options(extra_args: Any) -> list[tuple[str, str]]:
    """Options of select parameters as (label, value): one `label:value` per line."""
    raw = (extra_args or {}).get('options', '') if isinstance(extra_args, dict) else ''
    if isinstance(raw, list):
        lines = [str(item) for item in raw]
    else:
        lines = str(raw or '').splitlines()
    options = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        label, sep, value = line.partition(':')
        if not sep:
            label = value = line
        options.append((label.strip(), value.strip()))
    return options


def _int_or_none(value: Any) -> int | None:
    if value in (None, ''):
        return None
    if isinstance(value, bool):
        raise ParameterError(_('Enter a whole number'))
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ParameterError(_('Enter a whole number'))


def _number_or_none(value: Any) -> float | None:
    if value in (None, ''):
        return None
    if isinstance(value, bool):
        raise ParameterError(_('Enter a number'))
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ParameterError(_('Enter a number'))


def _rules(var: Any) -> dict:
    extra = getattr(var, 'extra_args', None)
    return extra if isinstance(extra, dict) else {}


def _check_text(value: str, rules: dict, max_length: int) -> str:
    min_length = _int_or_none(rules.get('min_length'))
    limit = _int_or_none(rules.get('max_length')) or max_length
    limit = min(limit, max_length)
    if len(value) > limit:
        raise ParameterError(_('Enter at most {count} characters').format(count=limit))
    if min_length and len(value) < min_length:
        raise ParameterError(_('Enter at least {count} characters').format(count=min_length))
    pattern = rules.get('pattern')
    if pattern and value:
        if len(value) > PATTERN_INPUT_MAX_LENGTH:
            raise ParameterError(_('The value is too long to check against the pattern'))
        try:
            matched = re.fullmatch(str(pattern), value)
        except re.error:
            raise ParameterError(_('The pattern of this parameter is invalid'))
        if not matched:
            message = rules.get('pattern_message') or _('The value does not match the required format')
            raise ParameterError(str(message))
    return value


def _check_number(value: Any, rules: dict) -> int | float:
    integer = rules.get('integer', True) is not False
    if isinstance(value, bool):
        raise ParameterError(_('Enter a number'))
    try:
        number = float(str(value).strip()) if not isinstance(value, (int, float)) else value
    except (TypeError, ValueError):
        raise ParameterError(_('Enter a number'))
    if number != number or abs(number) > NUMBER_LIMIT:  # NaN or out of range
        raise ParameterError(_('Enter a number'))
    if integer:
        if float(number) != int(number):
            raise ParameterError(_('Enter a whole number'))
        number = int(number)
    else:
        number = float(number)
    low, high = _number_or_none(rules.get('min')), _number_or_none(rules.get('max'))
    if low is not None and number < low:
        raise ParameterError(_('Enter a value of at least {value}').format(value=rules.get('min')))
    if high is not None and number > high:
        raise ParameterError(_('Enter a value of at most {value}').format(value=rules.get('max')))
    return number


def _check_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    word = str(value).strip().lower()
    if word in TRUE_WORDS:
        return True
    if word in FALSE_WORDS:
        return False
    raise ParameterError(_('Enter true or false'))


def _as_list(value: Any) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith('['):
            try:
                loaded = json.loads(text)
            except ValueError:
                loaded = None
            if isinstance(loaded, list):
                return loaded
        return [item.strip() for item in text.split(',') if item.strip()]
    raise ParameterError(_('Choose from the options'))


def is_empty(value: Any) -> bool:
    return value is None or value == '' or value == [] or value == ()


def coerce_value(var: Any, value: Any) -> Any:
    """The typed value of a non-empty run value, or ParameterError."""
    rules = _rules(var)
    kind = getattr(var, 'type', FieldType.text) or FieldType.text
    if kind == FieldType.number:
        return _check_number(value, rules)
    if kind == FieldType.bool:
        return _check_bool(value)
    if kind == FieldType.multi_select:
        allowed = [option for _label, option in parse_options(rules)]
        chosen = []
        for item in _as_list(value):
            item = str(item)
            if item not in allowed:
                raise ParameterError(_('Choose from the options'))
            if item not in chosen:
                chosen.append(item)
        return chosen
    if isinstance(value, (dict, list)):
        raise ParameterError(_('Enter text'))
    text = value if isinstance(value, str) else str(value)
    if kind == FieldType.select:
        allowed = [option for _label, option in parse_options(rules)]
        if text not in allowed:
            raise ParameterError(_('Choose from the options'))
        return text
    if kind == FieldType.textarea:
        return _check_text(text, rules, TEXTAREA_MAX_LENGTH)
    if kind == FieldType.secret:
        return _check_text(text, rules, SECRET_MAX_LENGTH)
    return _check_text(text, rules, TEXT_MAX_LENGTH)


def typed_default(var: Any) -> Any:
    """The stored default of a non-secret parameter as its typed value; None when unset
    or no longer valid (the run then reports it)."""
    raw = getattr(var, 'default_value', None)
    if getattr(var, 'type', None) == FieldType.secret or raw is None or raw == '':
        return None
    try:
        return coerce_value(var, raw)
    except ParameterError:
        return raw


def check_definition(kind: str, rules: dict) -> dict:
    """Validated type settings of a parameter, kept in `extra_args`."""
    from ops.job_inputs import input_rules
    cleaned = input_rules(kind, rules)
    if kind in (FieldType.select, FieldType.multi_select):
        options = parse_options(rules)
        if not options:
            raise ParameterError(_('Add at least one option, one per line as label:value'))
        if len(options) > OPTIONS_MAX:
            raise ParameterError(_('Add at most {count} options').format(count=OPTIONS_MAX))
        values = [value for _label, value in options]
        if len(set(values)) != len(values) or not all(values):
            raise ParameterError(_('Option values must be unique and not empty'))
        cleaned['options'] = '\n'.join(f'{label}:{value}' for label, value in options)
    if kind in (FieldType.text, FieldType.textarea, FieldType.secret):
        low, high = _int_or_none(rules.get('min_length')), _int_or_none(rules.get('max_length'))
        limit = {FieldType.text: TEXT_MAX_LENGTH, FieldType.textarea: TEXTAREA_MAX_LENGTH}.get(
            kind, SECRET_MAX_LENGTH)
        if low is not None and low < 0 or high is not None and high < 1:
            raise ParameterError(_('Length limits must be positive'))
        if high is not None and high > limit:
            raise ParameterError(_('The maximum length is at most {count}').format(count=limit))
        if low is not None and high is not None and low > high:
            raise ParameterError(_('The minimum length is larger than the maximum length'))
        if low:
            cleaned['min_length'] = low
        if high:
            cleaned['max_length'] = high
    if kind in (FieldType.text, FieldType.textarea):
        pattern = str(rules.get('pattern') or '')
        if pattern:
            if len(pattern) > PATTERN_MAX_LENGTH:
                raise ParameterError(_('The pattern is at most {count} characters').format(count=PATTERN_MAX_LENGTH))
            try:
                re.compile(pattern)
            except re.error as e:
                raise ParameterError(_('Invalid pattern: {error}').format(error=e))
            cleaned['pattern'] = pattern
            message = str(rules.get('pattern_message') or '')[:256]
            if message:
                cleaned['pattern_message'] = message
    if kind == FieldType.number:
        integer = rules.get('integer', True) not in (False, 'false', 0, '0')
        low, high = _number_or_none(rules.get('min')), _number_or_none(rules.get('max'))
        for bound in (low, high):
            if bound is not None and (bound != bound or abs(bound) > NUMBER_LIMIT):
                raise ParameterError(_('Enter a number'))
        if low is not None and high is not None and low > high:
            raise ParameterError(_('The minimum is larger than the maximum'))
        cleaned['integer'] = integer
        for key, bound in (('min', low), ('max', high)):
            if bound is not None:
                cleaned[key] = int(bound) if integer and bound == int(bound) else bound
    return cleaned


def stored_default(var: Any, value: Any) -> str:
    """How a validated default value is kept in `Variable.default_value`."""
    if is_empty(value):
        return ''
    typed = coerce_value(var, value)
    if isinstance(typed, bool):
        return 'true' if typed else 'false'
    if isinstance(typed, list):
        return json.dumps(typed, ensure_ascii=False)
    return str(typed)


def _given(values: dict, name: str) -> tuple[bool, Any]:
    for key in (name, prefixed(name), unprefixed(name)):
        if key in values:
            return True, values[key]
    return False, None


def resolve_run_parameters(
        variables: Iterable[Any], given: dict | None, *, base: dict | None = None,
        secrets: dict | None = None, extra_allowed: bool = True,
) -> tuple[dict, dict]:
    """The run values of a job: `(parameters, secret_parameters)`, keys prefixed.

    Each parameter takes the value given for the run, else the value of `base` (the
    parameters of the execution being retried), else its default. Secrets come from
    `secrets` (values given again for a retry) or the run values, else the stored secret
    default; a masked value means "keep". Raises ParameterError with a dict of messages.
    """
    given = dict(given or {})
    base = dict(base or {})
    secrets = dict(secrets or {})
    parameters: dict[str, Any] = {}
    secret_values: dict[str, str] = {}
    errors: dict[str, str] = {}
    defined = set()
    for var in variables:
        name = var.var_name or ''
        if not name:
            continue
        key = prefixed(name)
        defined.update({name, key, unprefixed(name)})
        label = var.name or name
        if getattr(var, 'input_source', 'auto') not in ('auto', 'runtime'):
            if _given(given, name)[0] or _given(secrets, name)[0]:
                errors[name] = _('{name} is bound by the job').format(name=label)
            continue
        if var.type == FieldType.secret:
            found, value = _given(secrets, name)
            if not found or is_empty(value) or value == SECRET_MASK:
                found, value = _given(given, name)
            if not found or is_empty(value) or value == SECRET_MASK:
                value = var.secret_default or ''
        else:
            found, value = _given(given, name)
            if not found:
                found, value = _given(base, name)
            if not found:
                value = typed_default(var)
        if is_empty(value):
            if getattr(var, 'input_provided', False):
                continue
            if var.required:
                errors[name] = _('{name} is required').format(name=label)
                continue
            if var.type == FieldType.bool:
                parameters[key] = False
            elif var.type == FieldType.multi_select:
                parameters[key] = []
            elif var.type == FieldType.number:
                parameters[key] = None
            else:
                parameters[key] = ''
            continue
        try:
            typed = coerce_value(var, value)
        except ParameterError as e:
            errors[name] = f'{label}: {e}'
            continue
        if var.type == FieldType.secret:
            secret_values[key] = typed
            parameters[key] = SECRET_MASK
        else:
            parameters[key] = typed
    # Keys without a definition (older jobs, the legacy parameter form) stay literal text.
    for key, value in given.items():
        if str(key) in defined or not extra_allowed:
            continue
        name = prefixed(str(key))
        if unprefixed(name).lower().startswith('ansible_'):
            errors[str(key)] = _('Names starting with ansible_ are reserved by Ansible')
            continue
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        parameters[name] = '' if value is None else str(value)[:TEXTAREA_MAX_LENGTH]
    if errors:
        raise ParameterError(errors)
    return parameters, secret_values


def secret_names_to_ask(variables: Iterable[Any], parameters: dict | None) -> list[dict]:
    """Secret parameters of an execution that a retry cannot fill in by itself: they were
    given at run time and the job keeps no default for them."""
    parameters = parameters or {}
    names = []
    for var in variables:
        if getattr(var, 'input_source', 'auto') not in ('auto', 'runtime'):
            continue
        if var.type != FieldType.secret or var.secret_default:
            continue
        key = prefixed(var.var_name or '')
        if parameters.get(key) == SECRET_MASK or (var.required and not getattr(var, 'input_provided', False)):
            names.append({'var_name': var.var_name, 'name': var.name or var.var_name, 'required': var.required})
    return names


def render_arg_value(value: Any) -> str:
    """A run value as text in a command line."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (list, tuple)):
        return ','.join(render_arg_value(item) for item in value)
    return str(value)


class SecretMasker:
    """Replace known secret values in text and data written for people to read."""

    def __init__(self, secrets: Iterable[Any] = ()):
        needles = set()
        for secret in secrets:
            if not isinstance(secret, str) or len(secret) < MASK_MIN_LENGTH:
                continue
            forms = {secret, secret.strip()}
            # Multi-line secrets (keys, files) also show up line by line (stdout_lines).
            if '\n' in secret.strip():
                forms.update(line.strip() for line in secret.splitlines() if len(line.strip()) >= MASK_LINE_MIN_LENGTH)
            for form in forms:
                needles.add(form)
                # As it appears inside JSON strings (results, logs of JSON output).
                needles.add(json.dumps(form, ensure_ascii=False)[1:-1])
                needles.add(json.dumps(form)[1:-1])
        # Longest first, so a secret containing another one is masked whole.
        self.needles = sorted((n for n in needles if len(n) >= MASK_MIN_LENGTH), key=len, reverse=True)

    def __bool__(self) -> bool:
        return bool(self.needles)

    def text(self, value: Any) -> Any:
        if not self.needles or not isinstance(value, str):
            return value
        for needle in self.needles:
            if needle in value:
                value = value.replace(needle, SECRET_MASK)
        return value

    def data(self, value: Any) -> Any:
        if not self.needles:
            return value
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(k) if isinstance(k, str) else k: self.data(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.data(item) for item in value]
        return value


class _MaskingStream:
    """Stand-in for sys.stdout/sys.stderr that masks the secrets of the running jobs.

    The job log is what the worker prints (ansible-runner echoes Ansible's output). The
    masks of every run in progress apply, whichever thread prints: masking another run's
    output with these values only hides more.
    """

    def __init__(self, stream: Any):
        self._stream = stream

    def write(self, data: Any) -> Any:
        if isinstance(data, str) and _active_maskers:
            for masker in list(_active_maskers.values()):
                data = masker.text(data)
        return self._stream.write(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


_active_maskers: dict[int, SecretMasker] = {}
_maskers_lock = threading.Lock()


@contextmanager
def masking_output(masker: SecretMasker) -> Iterator[None]:
    if not masker:
        yield
        return
    with _maskers_lock:
        for name in ('stdout', 'stderr'):
            stream = getattr(sys, name)
            if not isinstance(stream, _MaskingStream):
                setattr(sys, name, _MaskingStream(stream))
        _active_maskers[id(masker)] = masker
    try:
        yield
    finally:
        with _maskers_lock:
            _active_maskers.pop(id(masker), None)
