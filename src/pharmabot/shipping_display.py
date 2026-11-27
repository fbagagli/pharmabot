from collections.abc import Sequence
from decimal import Decimal

from pharmabot.models import Pharmacy
from pharmabot.services.price_optimizer import Order, Solution


def shipping_text(
    cost: Decimal | None, conflict: bool = False, *, currency_first: bool = True
) -> str:
    if conflict:
        return "Sconosciuta (dati in conflitto)"
    if cost is None:
        return "Sconosciuta"
    if cost == 0:
        return "Gratuita"
    return f"€ {cost:.2f}" if currency_first else f"{cost:.2f} €"


def shipping_policy_text(pharmacy: Pharmacy) -> str:
    base = shipping_text(pharmacy.base_shipping_cost, pharmacy.shipping_conflict)
    threshold = pharmacy.free_shipping_threshold
    details = f"Base: {base.replace('€ ', '€')}"
    if threshold is not None:
        if pharmacy.free_shipping_strict is None:
            details += f", {threshold_text(threshold, None)}"
        else:
            comparison = "oltre" if pharmacy.free_shipping_strict else "da"
            details += f", gratuita {comparison} €{threshold:.2f}"
    return details


def solution_summary(solutions: Sequence[Solution]) -> str:
    best = min(
        (solution for solution in solutions if solution.is_verified), default=None
    )
    if best is not None:
        pharmacies = ", ".join(order.pharmacy.name for order in best.orders)
        return (
            f"Migliore soluzione verificabile: € {best.total_cost:.2f} · {pharmacies}"
        )
    return "Nessuna soluzione completa con spedizioni verificabili."


def solution_total_text(solution: Solution) -> str:
    if solution.is_verified:
        return f"Total: € {solution.total_cost:.2f}"
    total = f"Limite inferiore: € {solution.total_cost:.2f}"
    if solution.maximum_savings is not None:
        total += f" · Risparmio massimo teorico: € {solution.maximum_savings:.2f}"
    return total


def order_total_text(order: Order) -> str:
    if order.shipping_cost is None:
        return f"Limite inferiore: € {order.total_cost:.2f}"
    return f"€ {order.total_cost:.2f}"


def threshold_text(threshold: Decimal | None, strict: bool | None = False) -> str:
    if threshold is None:
        return "—"
    if strict is None:
        return f"Soglia {threshold:.2f} € (a parità da verificare)"
    comparison = "Oltre" if strict else "Da"
    return f"{comparison} {threshold:.2f} €"
