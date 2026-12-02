# -*- coding: utf-8 -*-
#
import random
import secrets
import socket
import string
import struct
from collections.abc import Iterable as _Iterable, MutableSequence as _MutableSequence, Sequence as _Sequence
from datetime import date as _date, datetime as _datetime
from typing import overload as _overload

string_punctuation = '!#$%&()*+,-.:;<=?@[]_~'


@_overload
def random_datetime(date_start: _datetime, date_end: _datetime) -> _datetime: ...


@_overload
def random_datetime(date_start: _date, date_end: _date) -> _date: ...


def random_datetime(date_start: _date, date_end: _date) -> _date:
    random_delta = (date_end - date_start) * random.random()
    return date_start + random_delta


def random_ip() -> str:
    return socket.inet_ntoa(struct.pack('>I', random.randint(1, 0xffffffff)))


def random_replace_char[T](seq: _MutableSequence[T], chars: _Sequence[T], length: int) -> _MutableSequence[T]:
    using_index = set()

    if length > len(seq):
        raise ValueError('Not enough positions available for replacement')

    while length > 0:
        index = secrets.randbelow(len(seq))
        if index in using_index:
            continue
        seq[index] = secrets.choice(chars)
        using_index.add(index)
        length -= 1
    return seq


def remove_exclude_char(s: str, exclude_chars: _Iterable[str]) -> str:
    for i in exclude_chars:
        s = s.replace(i, '')
    return s


def random_string(
        length: int, lower: bool = True, upper: bool = True, digit: bool = True,
        special_char: bool = False, exclude_chars: _Iterable[str] = '', symbols: str = string_punctuation
) -> str:
    if not any([lower, upper, digit]):
        raise ValueError('At least one of `lower`, `upper`, `digit` must be `True`')
    if length < 4:
        raise ValueError('The length of the string must be greater than 3')

    char_list = []
    if lower:
        lower_chars = remove_exclude_char(string.ascii_lowercase, exclude_chars)
        if not lower_chars:
            raise ValueError('After excluding characters, no lowercase letters are available.')
        char_list.append(lower_chars)

    if upper:
        upper_chars = remove_exclude_char(string.ascii_uppercase, exclude_chars)
        if not upper_chars:
            raise ValueError('After excluding characters, no uppercase letters are available.')
        char_list.append(upper_chars)

    if digit:
        digit_chars = remove_exclude_char(string.digits, exclude_chars)
        if not digit_chars:
            raise ValueError('After excluding characters, no digits are available.')
        char_list.append(digit_chars)

    secret_chars = [secrets.choice(chars) for chars in char_list]

    all_chars = ''.join(char_list)

    remaining_length = length - len(secret_chars)
    seq = [secrets.choice(all_chars) for _ in range(remaining_length)]

    if special_char:
        special_chars = remove_exclude_char(symbols, exclude_chars)
        if not special_chars:
            raise ValueError('After excluding characters, no special characters are available.')
        symbol_num = length // 16 + 1
        seq = random_replace_char(seq, special_chars, symbol_num)
    secret_chars += seq

    secrets.SystemRandom().shuffle(secret_chars)
    return ''.join(secret_chars)
