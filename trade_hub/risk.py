from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN


@dataclass(frozen=True)
class PositionSizing:
    risk_budget: float
    risk_fraction: float
    notional: float
    margin_required: float
    quantity: float
    leverage: float


def calculate_position(*, equity: float, entry: float, stop_loss: float,
                       leverage: float = 10.0, risk_fraction: float = 0.01,
                       fee_rate_round_trip: float = 0.001,
                       slippage_fraction: float = 0.0005) -> PositionSizing:
    values = (equity, entry, stop_loss, leverage, risk_fraction)
    if any(value <= 0 for value in values):
        raise ValueError("All sizing inputs must be positive")
    distance = abs(entry - stop_loss) / entry
    if distance <= 0 or distance >= 1:
        raise ValueError("Invalid stop distance")
    if not 0 < risk_fraction <= 0.01:
        raise ValueError("Risk fraction must be > 0 and <= 1%")
    reserve = fee_rate_round_trip + slippage_fraction
    effective_loss_fraction = distance + reserve
    risk_budget = equity * risk_fraction
    notional = risk_budget / effective_loss_fraction
    margin = notional / leverage
    quantity = notional / entry
    return PositionSizing(risk_budget, effective_loss_fraction, notional, margin, quantity, leverage)



@dataclass(frozen=True)
class ExchangePositionSizing:
    quantity: Decimal
    notional: Decimal
    margin_required: Decimal
    risk_budget: Decimal
    estimated_risk: Decimal
    quantity_step: Decimal
    leverage: Decimal


def calculate_exchange_position(*, equity, entry, stop_loss, instrument,
                                leverage=10, risk_fraction="0.01",
                                fee_rate_round_trip="0.001",
                                slippage_fraction="0.0005",
                                available_balance=None) -> ExchangePositionSizing:
    """Conservative, non-executing linear-contract sizing with exchange filters."""
    equity = Decimal(str(equity))
    entry = Decimal(str(entry))
    stop_loss = Decimal(str(stop_loss))
    leverage = Decimal(str(leverage))
    risk_fraction = Decimal(str(risk_fraction))
    fee_rate = Decimal(str(fee_rate_round_trip))
    slippage = Decimal(str(slippage_fraction))
    step = Decimal(str(instrument.get("quantityPrecision", "0")))
    min_qty = Decimal(str(instrument.get("minOrderQty", "0")))
    min_amount = Decimal(str(instrument.get("minOrderAmount", "0")))
    max_qty = Decimal(str(instrument.get("maxOrderQty", "0")))

    if min(equity, entry, stop_loss, leverage, step) <= 0:
        raise ValueError("Equity, entry, stop, leverage, and quantity step must be positive")
    if not 0 < risk_fraction <= Decimal("0.01"):
        raise ValueError("Risk fraction must be > 0 and <= 1%")
    if fee_rate < 0 or slippage < 0:
        raise ValueError("Fee and slippage reserves cannot be negative")
    distance = abs(entry - stop_loss)
    if distance <= 0 or distance >= entry:
        raise ValueError("Invalid stop distance")
    if min_qty < 0 or min_amount < 0 or max_qty < 0:
        raise ValueError("Invalid exchange quantity or amount limits")

    risk_budget = equity * risk_fraction
    loss_per_unit = distance + entry * (fee_rate + slippage)
    raw_quantity = risk_budget / loss_per_unit
    quantity = (raw_quantity / step).to_integral_value(rounding=ROUND_DOWN) * step
    if max_qty > 0 and quantity > max_qty:
        quantity = (max_qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    if quantity < min_qty or quantity <= 0:
        raise ValueError("Risk-sized quantity is below LBank minimum order quantity")

    notional = quantity * entry
    if notional < min_amount:
        raise ValueError("Risk-sized order value is below LBank minimum order amount")
    margin_required = notional / leverage
    if available_balance is not None and margin_required > Decimal(str(available_balance)):
        raise ValueError("Required margin exceeds LBank available balance")

    estimated_risk = quantity * loss_per_unit
    if estimated_risk > risk_budget:
        raise ValueError("Rounded order exceeds the configured risk budget")
    return ExchangePositionSizing(
        quantity=quantity, notional=notional, margin_required=margin_required,
        risk_budget=risk_budget, estimated_risk=estimated_risk,
        quantity_step=step, leverage=leverage,
    )
