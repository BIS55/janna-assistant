"""Shared local validation for editable task fields; no network or persistence."""

import re
from datetime import date


def validate_fields(fields):
    if not fields or set(fields) - {'title', 'description', 'priority', 'due_date'}:
        raise ValueError('Invalid task fields')
    result = dict(fields)
    for name, maximum, minimum in (('title', 250, 1), ('description', 3000, 0)):
        if name in result:
            value = result[name]
            if not isinstance(value, str):
                raise ValueError('Invalid text field')
            value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
            if not minimum <= len(value) <= maximum:
                raise ValueError('Invalid text length')
            result[name] = value
    if 'priority' in result and result['priority'] not in ('low', 'normal', 'high'):
        raise ValueError('Invalid priority')
    if 'due_date' in result and result['due_date'] is not None:
        value = result['due_date']
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
            raise ValueError('Invalid date')
        date.fromisoformat(value)
    return result
