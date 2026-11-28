from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def indian_currency_amount(value):
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, TypeError, ValueError):
        return value

    formatted = f"{amount:.2f}"
    sign = "-" if formatted.startswith("-") else ""
    whole, fractional = formatted.lstrip("-").split(".")
    if len(whole) > 3:
        trailing = whole[-3:]
        leading = whole[:-3]
        groups = []
        while leading:
            groups.append(leading[-2:])
            leading = leading[:-2]
        whole = f"{','.join(reversed(groups))},{trailing}"
    return f"{sign}{whole}.{fractional}"
