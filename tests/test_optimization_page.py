import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import Session

from pharmabot.gui.pages import optimization
from pharmabot.models import Pharmacy
from pharmabot.services.price_optimizer import InventoryMatch, Order, Solution


@pytest.fixture
def solution() -> Solution:
    pharmacy = Pharmacy(
        name="PharmaA",
        website_url="https://example.com",
        base_shipping_cost=Decimal("3.00"),
        free_shipping_threshold=Decimal("50.00"),
    )
    match = InventoryMatch(
        product_id=101,
        price=Decimal("12.50"),
        quantity_needed=2,
        subtotal=Decimal("25.00"),
    )
    order = Order(
        pharmacy=pharmacy,
        items=[match],
        items_cost=Decimal("25.00"),
        shipping_cost=Decimal("3.00"),
        total_cost=Decimal("28.00"),
    )
    return Solution(orders=[order], total_cost=Decimal("28.00"))


@pytest.fixture
def ui(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    ui = MagicMock()
    monkeypatch.setattr(optimization, "ui", ui)
    return ui


def test_run_optimization_click(
    ui: MagicMock, session: Session, solution: Solution
) -> None:
    ui.number.return_value.classes.return_value.value = 2
    ui.input.return_value.props.return_value.classes.return_value.value = "5,2"
    optimize_button, save_button = MagicMock(), MagicMock()
    ui.button.side_effect = [optimize_button, save_button]

    with (
        patch.object(optimization.database, "is_connected", return_value=True),
        patch.object(
            optimization.basket_service, "optimize_basket", return_value=[solution]
        ) as optimize,
        patch.object(
            optimization.run,
            "io_bound",
            new=AsyncMock(side_effect=lambda task: task()),
        ) as io_bound,
    ):
        optimization.render()
        save_button.disable.assert_called_once_with()
        event, handler = optimize_button.on.call_args.args
        assert event == "click"
        asyncio.run(handler())

    io_bound.assert_awaited_once()
    optimize.assert_called_once_with(session, limit="5,2", max_orders=2)
    save_button.enable.assert_called_once_with()
    ui.table.assert_called_once()
    row = ui.table.call_args.kwargs["rows"][0]
    assert row["pharmacy"] == "PharmaA"
    assert row["shop_url"] == "https://example.com"

    ui.button.call_args.kwargs["on_click"]()
    contents, filename = ui.download.call_args.args
    assert filename == "optimization_results.txt"
    assert "PharmaA" in contents.decode()


def test_save_results(ui: MagicMock, solution: Solution) -> None:
    optimization.save_results([solution])

    ui.download.assert_called_once()
    content, filename = ui.download.call_args.args
    assert filename == "optimization_results.txt"
    assert "Total: € 28.00" in content.decode()
    ui.notify.assert_called_once_with("Download started", type="positive")


def test_format_solution_text(solution: Solution) -> None:
    text = optimization.format_solution_text([solution])

    assert "--- Solutions with 1 Order ---" in text
    assert "Option 1 (Total: € 28.00)" in text
    assert "Pharmacy: PharmaA" in text
    assert "Sito: https://example.com" in text
    assert "Items Cost: € 25.00" in text
    assert "Shipping: € 3.00" in text
    assert "Free shipping threshold: € 50.00" in text
    assert "ID 101: x2 @ € 12.50" in text
