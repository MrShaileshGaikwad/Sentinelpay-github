from django import template

from payments.gateway import SIMULATOR_MERCHANTS

register = template.Library()


@register.filter
def transaction_title(item):
    if item.beneficiary_id:
        return item.beneficiary.name
    if item.payment_id:
        merchant = SIMULATOR_MERCHANTS.get(item.payment.merchant_code)
        if merchant:
            return merchant[0]
    return item.description or item.get_transaction_type_display()
