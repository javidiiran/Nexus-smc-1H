from __future__ import annotations

from dataclasses import dataclass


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
