from bisect import insort_right
from decimal import Decimal
from typing import Any, List, Dict, Set, Optional, Tuple
from itertools import combinations
from pydantic import BaseModel
from sqlmodel import Session, select
from pharmabot.models import Pharmacy, Offer, BasketItem

# --- Data Structures (Pydantic) ---


class BasketContent(BaseModel):
    items: Dict[int, int]


class InventoryMatch(BaseModel):
    product_id: int
    price: Decimal
    quantity_needed: int
    subtotal: Decimal


class PharmacyInventory(BaseModel):
    """
    Represents what a single pharmacy has in stock matching the basket.
    """

    pharmacy: Pharmacy
    matches: List[InventoryMatch]
    product_ids: Set[int] = set()

    class Config:
        arbitrary_types_allowed = True

    def __init__(self, **data: Any) -> None:
        super().__init__(**data)
        self.product_ids = {m.product_id for m in self.matches}

    def has_product(self, product_id: int) -> bool:
        return product_id in self.product_ids

    def get_match(self, product_id: int) -> Optional[InventoryMatch]:
        for m in self.matches:
            if m.product_id == product_id:
                return m
        return None


class Order(BaseModel):
    """
    Represents a finalized order from a specific pharmacy.
    """

    pharmacy: Pharmacy
    items: List[InventoryMatch]
    items_cost: Decimal
    shipping_cost: Decimal | None
    # When shipping is unknown, this is the lower bound for the order.
    total_cost: Decimal

    class Config:
        arbitrary_types_allowed = True


class Solution(BaseModel):
    """
    Represents a complete solution (potentially multi-order).
    """

    orders: List[Order]
    # Sum of product prices and known shipping. Exact only when is_verified.
    total_cost: Decimal
    maximum_savings: Decimal | None = None

    @property
    def is_verified(self) -> bool:
        return all(order.shipping_cost is not None for order in self.orders)

    @property
    def order_count(self) -> int:
        return len(self.orders)

    def __lt__(self, other: "Solution") -> bool:
        return (not self.is_verified, self.total_cost) < (
            not other.is_verified,
            other.total_cost,
        )


# --- The Logic Class ---


class PriceOptimizer:
    def __init__(
        self, basket: BasketContent, inventories: List[PharmacyInventory]
    ) -> None:
        self.basket = basket
        self.inventories = inventories

    @classmethod
    def from_session(
        cls, session: Session, basket_items: List[BasketItem]
    ) -> "PriceOptimizer":
        basket_map = {b.product_id: b.quantity for b in basket_items}
        product_ids = list(basket_map.keys())
        basket_content = BasketContent(items=basket_map)

        # Fetch offers + pharmacy info
        statement = (
            select(Offer, Pharmacy)
            .join(Pharmacy)
            .where(Offer.product_id.in_(product_ids))
        )
        results = session.exec(statement).all()

        pharmacies: dict[int, Pharmacy] = {}
        prices: dict[int, set[tuple[int, Decimal]]] = {}
        for offer, pharmacy in results:
            pharmacies[offer.pharmacy_id] = pharmacy
            prices.setdefault(offer.pharmacy_id, set()).add(
                (offer.product_id, offer.price)
            )

        inventories = []
        for pharmacy_id, pharmacy_prices in prices.items():
            matches = [
                InventoryMatch(
                    product_id=product_id,
                    price=price,
                    quantity_needed=basket_map[product_id],
                    subtotal=price * basket_map[product_id],
                )
                for product_id, price in sorted(pharmacy_prices)
            ]
            inventories.append(
                PharmacyInventory(pharmacy=pharmacies[pharmacy_id], matches=matches)
            )

        return cls(basket=basket_content, inventories=inventories)

    def find_best_solutions(
        self, max_orders: int = 1, limits: Dict[int, int] | None = None
    ) -> List[Solution]:
        """Return verified and potentially cheaper unverified solutions per order count."""
        verified: list[Solution] = []
        unverified: list[Solution] = []
        max_orders = min(max_orders, len(self.basket.items), len(self.inventories))
        for k in range(1, max_orders + 1):
            limit = 3 if limits is None else limits.get(k, 0)
            if limit <= 0:
                continue
            known, unknown = self._find_solutions_for_k_orders(k, limit)
            verified.extend(known)
            unverified.extend(unknown)

        if verified:
            best_cost = min(solution.total_cost for solution in verified)
            unverified = [
                solution for solution in unverified if solution.total_cost < best_cost
            ]
            for solution in unverified:
                solution.maximum_savings = best_cost - solution.total_cost

        return verified + unverified

    def _find_solutions_for_k_orders(
        self, k: int, limit: int
    ) -> tuple[list[Solution], list[Solution]]:
        candidates: dict[bool, list[Solution]] = {True: [], False: []}
        for combo in combinations(self.inventories, k):
            cutoffs = {
                verified: solutions[-1].total_cost
                if len(solutions) == limit
                else Decimal("Infinity")
                for verified, solutions in candidates.items()
            }
            for solution in self._solve_assignment(combo, cutoffs):
                ranked = candidates[solution.is_verified]
                insort_right(ranked, solution, key=lambda result: result.total_cost)
                if len(ranked) > limit:
                    ranked.pop()

        return candidates[True], candidates[False]

    def _solve_assignment(
        self, inventories: Tuple[PharmacyInventory, ...], cutoffs: dict[bool, Decimal]
    ) -> list[Solution]:
        options_by_product: dict[int, list[tuple[int, InventoryMatch]]] = {
            pid: [] for pid in self.basket.items
        }
        for index, inventory in enumerate(inventories):
            for match in inventory.matches:
                options_by_product[match.product_id].append((index, match))

        options = sorted(options_by_product.values(), key=len)
        if not all(options):
            return []

        pharmacies = [inventory.pharmacy for inventory in inventories]
        if all(
            not pharmacy.shipping_conflict
            and (
                (
                    pharmacy.base_shipping_cost is not None
                    and (
                        pharmacy.free_shipping_threshold is None
                        or pharmacy.free_shipping_strict is not None
                    )
                )
                or (
                    pharmacy.free_shipping_threshold == 0
                    and pharmacy.free_shipping_strict is False
                )
            )
            for pharmacy in pharmacies
        ):
            cutoffs[False] = Decimal("-Infinity")
        if any(
            pharmacy.shipping_conflict
            or (
                pharmacy.base_shipping_cost is None
                and pharmacy.free_shipping_threshold is None
            )
            for pharmacy in pharmacies
        ):
            cutoffs[True] = Decimal("-Infinity")

        # Shipping can drop as an order grows. Use only product prices to bound
        # unfinished assignments, and keep independent cutoffs for both result types.
        remaining_minimums = [Decimal(0)] * (len(options) + 1)
        for index in range(len(options) - 1, -1, -1):
            remaining_minimums[index] = remaining_minimums[index + 1] + min(
                match.subtotal for _, match in options[index]
            )

        assignments: list[list[InventoryMatch]] = [[] for _ in inventories]
        best: dict[bool, Solution] = {}

        def backtrack(index: int, product_cost: Decimal, empty_orders: int) -> None:
            if empty_orders > len(options) - index:
                return
            if product_cost + remaining_minimums[index] >= max(cutoffs.values()):
                return
            if index == len(options):
                evaluate()
                return

            for pharmacy_index, match in options[index]:
                assigned = assignments[pharmacy_index]
                was_empty = not assigned
                assigned.append(match)
                backtrack(
                    index + 1, product_cost + match.subtotal, empty_orders - was_empty
                )
                assigned.pop()

        def evaluate() -> None:
            orders = []
            for inventory, matches in zip(inventories, assignments):
                subtotal = sum((match.subtotal for match in matches), Decimal(0))
                shipping = inventory.pharmacy.shipping_for(subtotal)
                orders.append(
                    Order(
                        pharmacy=inventory.pharmacy,
                        items=matches[:],
                        items_cost=subtotal,
                        shipping_cost=shipping,
                        total_cost=subtotal
                        + (shipping if shipping is not None else Decimal(0)),
                    )
                )

            total = sum((order.total_cost for order in orders), Decimal(0))
            verified = all(order.shipping_cost is not None for order in orders)
            if total < cutoffs[verified]:
                best[verified] = Solution(orders=orders, total_cost=total)
                cutoffs[verified] = total

        backtrack(0, Decimal(0), len(inventories))
        return list(best.values())
