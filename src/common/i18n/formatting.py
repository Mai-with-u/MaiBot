from __future__ import annotations

from decimal import Decimal

from babel import Locale

from .loaders import to_babel_locale


def select_plural_category(locale: str, count: int | float | Decimal) -> str:
    babel_locale = Locale.parse(to_babel_locale(locale))
    return str(babel_locale.plural_form(count))
