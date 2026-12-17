import ast
import json

from common.local import exclude_encrypted_fields, similar_encrypted_pattern


def mask_sensitive_value(value, field_name=''):
    if (isinstance(field_name, str) and field_name not in exclude_encrypted_fields
            and similar_encrypted_pattern.search(field_name)):
        return '******'
    if isinstance(value, dict):
        return {key: mask_sensitive_value(item, key) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(mask_sensitive_value(item) for item in value)
    return value


def mask_stored_cloud_attrs(value):
    if not value:
        return value
    # DB logs stringify Python dictionaries. Some older values are JSON.
    try:
        try:
            attrs = json.loads(value)
        except ValueError:
            attrs = ast.literal_eval(value)
        if isinstance(attrs, dict):
            return str(mask_sensitive_value(attrs))
    except (SyntaxError, ValueError, RecursionError):
        pass
    return '******'
