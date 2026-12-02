from typing import overload


@overload
def bit(x: int) -> int: ...


@overload
def bit(x: float) -> float: ...


def bit(x: int | float) -> int | float:
    if x < 1:
        raise ValueError("x must be greater than 1")
    return 2 ** (x - 1)
