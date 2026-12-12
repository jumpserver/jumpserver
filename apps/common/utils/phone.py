from typing import TypeVar

T = TypeVar('T')


def normalize_phone_number(value: T) -> str | T:
    if isinstance(value, int) and not isinstance(value, bool):
        text = str(value)
    elif isinstance(value, str) and value:
        text = value
    else:
        return value

    import phonenumbers

    try:
        number = phonenumbers.parse(text, 'CN')
    except phonenumbers.NumberParseException:
        # Keep unparseable third-party values intact; API validation rejects them separately.
        return text
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
