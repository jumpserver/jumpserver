from django.utils.translation import gettext, gettext_noop


def translate_value(value: str | None) -> str | None:
    if not value:
        return value
    sps = ['. ', ': ']
    spb = {str(sp in value): sp for sp in sps}
    sp = spb.get('True')
    if not sp:
        return value

    tpl, data = value.split(sp, 1)
    return gettext(tpl + sp) + data


def i18n_fmt(tpl: str, *args: object) -> str:
    if '%' not in tpl:
        raise ValueError('Invalid template, should contains %')
    if not args:
        return tpl

    formatted_args = [str(arg) for arg in args]
    formatted_args = [arg.replace(', ', ' ') for arg in formatted_args]

    try:
        _ = tpl % tuple(formatted_args)
    except TypeError:
        raise ValueError('Invalid template, args not match: {} {}'.format(tpl, formatted_args))
    return tpl + ' % ' + ', '.join(formatted_args)


def i18n_trans(s: str) -> str:
    if ' % ' not in s:
        return gettext(s)
    tpl, args = s.split(' % ', 1)
    translated_args = [gettext(arg) for arg in args.split(', ')]
    try:
        return gettext(tpl) % tuple(translated_args)
    except TypeError:
        return gettext(tpl)


def hello() -> None:
    log = i18n_fmt(gettext_noop('Hello %s'), 'world')
    print(i18n_trans(log))
