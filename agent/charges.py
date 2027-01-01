"""
charges.py — What a delivery trade on NSE costs at Dhan.

Rates from https://dhan.co/pricing, read on 1 January 2027. Brokerage on delivery is zero.
Left out: the IPFT contribution, which is ₹0.01 on a trade of ₹1 crore.
"""
from decimal import ROUND_HALF_UP, Decimal

from agent.models import Side

STT = Decimal("0.001")            # 0.1%, on buys and sells
STAMP_DUTY = Decimal("0.00015")   # 0.015%, on buys only
EXCHANGE = Decimal("0.000030699") # 0.0030699%
SEBI = Decimal("0.000001")        # 0.0001%
GST = Decimal("0.18")             # on the exchange, SEBI and demat charges
DEMAT = Decimal(1250)             # ₹12.50 in paise, for each sale of a stock

_PAISA, _RUPEE = Decimal(1), Decimal(100)


def delivery_charges(side: Side, quantity: int, price_paise: int) -> int:
    """
    Total charges in paise for one order.

    Dhan rounds STT and stamp duty to a whole rupee on the day's total. Rounding each
    order instead can differ from the contract note by a rupee or so.
    """
    value = Decimal(quantity * price_paise)
    exchange, sebi = _round(value * EXCHANGE, _PAISA), _round(value * SEBI, _PAISA)
    total = _round(value * STT, _RUPEE) + exchange + sebi
    taxed = exchange + sebi
    if side is Side.BUY:
        total += _round(value * STAMP_DUTY, _RUPEE)
    else:
        total += DEMAT
        taxed += DEMAT
    return int(total + _round(taxed * GST, _PAISA))


def _round(amount: Decimal, unit: Decimal) -> Decimal:
    return (amount / unit).quantize(Decimal(1), ROUND_HALF_UP) * unit
