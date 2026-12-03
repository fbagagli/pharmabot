import logging
from typing import List

from nicegui import run, ui
from pharmabot import database
from pharmabot.gui.shop_links import add_shop_link_slot
from pharmabot.shop_links import shop_url
from pharmabot.services import basket as basket_service
from pharmabot.services.price_optimizer import Solution
from pharmabot.shipping_display import (
    order_total_text,
    shipping_policy_text,
    shipping_text,
    solution_summary,
    solution_total_text,
)

# Configure logger
logger = logging.getLogger(__name__)


def format_solution_text(solutions: List[Solution]) -> str:
    """Formats the solutions into a string for saving."""
    output = [solution_summary(solutions)] if solutions else []
    for heading, group in _solution_groups(solutions).items():
        output.append(f"--- {heading} ---\n")
        for idx, sol in enumerate(group, 1):
            output.append(f"Option {idx} ({solution_total_text(sol)})")
            for order in sol.orders:
                output.append(f"  Pharmacy: {order.pharmacy.name}")
                url = shop_url(order.pharmacy.website_url, order.pharmacy.profile_url)
                if url:
                    output.append(f"  Sito: {url}")
                output.append(f"  Items Cost: € {order.items_cost:.2f}")
                shipping = shipping_text(
                    order.shipping_cost, order.pharmacy.shipping_conflict
                )
                output.append(f"  Shipping: {shipping}")
                if order.pharmacy.free_shipping_threshold is not None:
                    strict = " (oltre)" if order.pharmacy.free_shipping_strict else ""
                    if order.pharmacy.free_shipping_strict is None:
                        strict = " (a parità da verificare)"
                    output.append(
                        f"  (Free shipping threshold: € {order.pharmacy.free_shipping_threshold:.2f}{strict})"
                    )
                output.append("  Items:")
                for match in order.items:
                    # We might need product name here.
                    # The Match object has product_id. We rely on the fact that we can't easily fetch names here
                    # without a session unless they are in the match or we pass a map.
                    # The PriceOptimizer.from_session does not seem to attach names to matches directly?
                    # Actually, we can fetch product names before optimization or assume we can't show them in text file easily
                    # without re-fetching.
                    # But wait, the GUI has them. We'll improve this later if needed.
                    output.append(
                        f"    - ID {match.product_id}: x{match.quantity_needed} @ € {match.price:.2f}"
                    )
            output.append("")  # Empty line between options
        output.append("")

    return "\n".join(output)


def save_results(solutions: List[Solution]) -> None:
    """Downloads the optimization results as a text file."""
    if not solutions:
        ui.notify("No results to save.", type="warning")
        return

    try:
        text_content = format_solution_text(solutions)
        ui.download(text_content.encode("utf-8"), "optimization_results.txt")
        ui.notify("Download started", type="positive")
    except Exception as e:
        logger.exception("Error saving results")
        ui.notify(f"Error saving results: {e}", type="negative")


@ui.refreshable
def render() -> None:
    """Render the Optimization page."""
    if not database.is_connected():
        ui.label("Please connect to a database in the Home tab.").classes(
            "text-lg text-grey-500 q-pa-md"
        )
        return

    # State to hold the latest solutions (using a dict for robust closure capture)
    state = {"solutions": []}

    ui.label("Basket Optimization").classes("text-h4 q-mb-md")

    # --- Configuration Section ---
    with ui.row().classes("w-full items-center gap-4 q-mb-md"):
        max_orders_input = ui.number("Max Orders", value=1, min=1, precision=0).classes(
            "w-32"
        )

        limit_input = (
            ui.input("Limit", value="3", placeholder="e.g. 3 or 5,2")
            .props('hint="Top N results per order count"')
            .classes("w-48")
        )

        # Tooltip for Limit
        with limit_input:
            ui.tooltip(
                "Comma-separated limits for each order count (e.g., '5,2' means top 5 for 1-order, top 2 for 2-orders)."
            )

        optimize_btn = ui.button("Optimize", icon="rocket")
        save_btn = ui.button(
            "Save Results",
            icon="save",
            color="secondary",
            on_click=lambda: save_results(state["solutions"]),
        )
        save_btn.disable()

    # --- Results Section ---
    results_container = ui.column().classes("w-full q-mt-md")

    async def run_optimization():
        results_container.clear()
        save_btn.disable()

        # Read inputs
        try:
            max_orders = int(max_orders_input.value or 1)
        except ValueError:
            max_orders = 1

        limit_str = limit_input.value or "3"

        # Define task wrapper
        def _task():
            with database.get_session() as session:
                return basket_service.optimize_basket(
                    session, limit=limit_str, max_orders=max_orders
                )

        # Run optimization
        with results_container:
            ui.spinner("dots", size="lg").classes("self-center")

        try:
            # Run in thread pool to avoid blocking UI
            solutions = await run.io_bound(_task)
        except Exception as e:
            results_container.clear()
            ui.notify(f"Optimization failed: {e}", type="negative")
            logger.exception("Optimization error")
            return

        results_container.clear()

        if not solutions:
            with results_container:
                ui.label("No solutions found matching the criteria.").classes(
                    "text-italic text-grey"
                )
            state["solutions"] = []
            save_btn.disable()
            return

        # Update state and enable save button
        state["solutions"] = solutions
        save_btn.enable()

        # Pre-fetch product names for display (optimization: do this once)
        # We need a session for this, or use a cached map.
        # Since solutions don't have product names, we fetch all products in basket.
        product_names = {}
        with database.get_session() as session:
            items = basket_service.list_basket_items(session)
            for item in items:
                product_names[item.product_id] = item.product.name

        # Display Results
        display_results(results_container, solutions, product_names)

    optimize_btn.on("click", run_optimization)


def _solution_groups(solutions: List[Solution]) -> dict[str, list[Solution]]:
    grouped: dict[tuple[bool, int], list[Solution]] = {}
    for solution in solutions:
        key = (not solution.is_verified, solution.order_count)
        grouped.setdefault(key, []).append(solution)

    sections = {}
    for (unverified, k), group in sorted(grouped.items()):
        heading = f"Solutions with {k} Order{'s' if k > 1 else ''}"
        if unverified:
            heading = f"Da verificare · {heading}"
        sections[heading] = group
    return sections


def display_results(
    container: ui.column, solutions: List[Solution], product_names: dict[int, str]
) -> None:
    """Render the solutions in the container."""
    with container:
        if solutions:
            ui.label(solution_summary(solutions)).classes("text-h6")
        for heading, group in _solution_groups(solutions).items():
            with (
                ui.expansion(heading, icon="shopping_bag")
                .classes("w-full bg-grey-200")
                .props("default-opened")
            ):
                if group[0].order_count == 1:
                    render_single_order_table(group, product_names)
                else:
                    render_multi_order_cards(group, product_names)


def render_single_order_table(
    solutions: List[Solution], product_names: dict[int, str]
) -> None:
    columns = [
        {"name": "pharmacy", "label": "Pharmacy", "field": "pharmacy", "align": "left"},
        {
            "name": "items_cost",
            "label": "Items Cost",
            "field": "items_cost",
            "align": "right",
        },
        {
            "name": "shipping",
            "label": "Shipping",
            "field": "shipping",
            "align": "right",
        },
        {
            "name": "total",
            "label": "Total"
            if solutions[0].is_verified
            else "Limite inferiore / risparmio",
            "field": "total",
            "align": "right",
            "sortable": True,
        },
        {"name": "details", "label": "Details", "field": "details", "align": "left"},
    ]

    rows = []
    for sol in solutions:
        order = sol.orders[0]
        rows.append(
            {
                "pharmacy": order.pharmacy.name,
                "shop_url": shop_url(
                    order.pharmacy.website_url, order.pharmacy.profile_url
                ),
                "items_cost": f"€ {order.items_cost:.2f}",
                "shipping": shipping_text(
                    order.shipping_cost, order.pharmacy.shipping_conflict
                ),
                "total": sol.total_cost,
                "total_fmt": order_total_text(order)
                if sol.is_verified
                else solution_total_text(sol),
                "details": shipping_policy_text(order.pharmacy),
            }
        )

    # Custom slot for Total to show formatted value
    table = ui.table(columns=columns, rows=rows, pagination=10).classes("w-full")
    add_shop_link_slot(table)
    table.add_slot(
        "body-cell-total",
        r"""
        <q-td key="total" :props="props">
            {{ props.row.total_fmt }}
        </q-td>
    """,
    )


def render_multi_order_cards(
    solutions: List[Solution], product_names: dict[int, str]
) -> None:
    for idx, sol in enumerate(solutions, 1):
        with ui.card().classes("w-full q-mb-sm"):
            with ui.row().classes("w-full items-center justify-between bg-blue-50 p-2"):
                ui.label(f"Option {idx}").classes("text-bold")
                ui.label(solution_total_text(sol)).classes("text-h6 text-primary")

            # Show breakdown per pharmacy
            with ui.row().classes("w-full q-pa-sm"):
                for order in sol.orders:
                    with ui.column().classes("col p-2 border rounded m-1"):
                        url = shop_url(
                            order.pharmacy.website_url, order.pharmacy.profile_url
                        )
                        if url:
                            ui.link(order.pharmacy.name, url, new_tab=True).classes(
                                "text-bold text-lg"
                            )
                        else:
                            ui.label(order.pharmacy.name).classes("text-bold text-lg")

                        # Costs
                        ui.label(f"Items: € {order.items_cost:.2f}").classes("text-sm")
                        shipping = shipping_text(
                            order.shipping_cost, order.pharmacy.shipping_conflict
                        )
                        ui.label(f"Shipping: {shipping}").classes("text-sm")
                        ui.label(order_total_text(order)).classes("text-bold")

                        ui.separator().classes("my-2")

                        # Items list
                        with ui.scroll_area().classes("h-32 w-full"):
                            for match in order.items:
                                p_name = product_names.get(
                                    match.product_id, f"Product {match.product_id}"
                                )
                                ui.label(
                                    f"{p_name} (x{match.quantity_needed})"
                                ).classes("text-xs")
                                ui.label(f"€ {match.price:.2f} ea").classes(
                                    "text-xs text-grey"
                                )
