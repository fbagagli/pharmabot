from contextlib import ExitStack
from unittest.mock import MagicMock, call, patch

import pytest
from typer.testing import CliRunner

from pharmabot.gui import app as gui_app
from pharmabot.gui.pages import basket, catalog, home, optimization, scraper
from pharmabot.main import app

runner = CliRunner()


def test_cli_gui_command() -> None:
    with patch("pharmabot.gui.run_gui") as run_gui:
        result = runner.invoke(app, ["gui"])
        assert result.exit_code == 0
        run_gui.assert_called_once()


def test_run_gui(monkeypatch: pytest.MonkeyPatch) -> None:
    native_ui = MagicMock()
    monkeypatch.setattr(gui_app, "ui", native_ui)

    gui_app.run_gui()

    native_ui.run.assert_called_once_with(
        gui_app.create_ui, native=True, title="Pharmabot", reload=False
    )


def test_create_ui(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = MagicMock()
    monkeypatch.setattr(gui_app, "ui", ui)
    tab_names = ["Home", "Catalog", "Basket", "Scraper", "Optimization"]
    tab_elements = [MagicMock(name=name) for name in tab_names]
    ui.tab.side_effect = tab_elements
    pages = (catalog, basket, scraper, optimization)

    with ExitStack() as patches:
        render_home = patches.enter_context(patch.object(home, "render"))
        render_pages = [
            patches.enter_context(patch.object(page, "render")) for page in pages
        ]

        gui_app.create_ui()

        assert [args[0] for args, _ in ui.tab.call_args_list] == tab_names
        tabs = ui.tabs.return_value.classes.return_value.__enter__.return_value
        ui.tab_panels.assert_called_once_with(tabs, value=tab_elements[0])
        assert ui.tab_panel.call_args_list == [call(tab) for tab in tab_elements]
        for render in render_pages:
            render.assert_called_once_with()
            render.refresh.assert_not_called()

        render_home.assert_called_once()
        render_home.call_args.kwargs["on_connect"]()
        for render in render_pages:
            render.refresh.assert_called_once_with()


@pytest.fixture
def home_ui(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    ui = MagicMock()
    monkeypatch.setattr(home, "ui", ui)
    return ui


def test_home_render(home_ui: MagicMock) -> None:
    home.render()

    home_ui.card.assert_called_once_with()
    home_ui.label.assert_called_once_with("Database Connection")
    home_ui.input.assert_called_once_with("Database Path", value="pharmabot.db")
    assert home_ui.button.call_args.args == ("Connect / Create",)
    assert callable(home_ui.button.call_args.kwargs["on_click"])


def test_home_connect_success(home_ui: MagicMock) -> None:
    on_connect = MagicMock()
    home_ui.input.return_value.classes.return_value.value = "/tmp/test.db"

    with patch.object(home.database, "init_db") as init_db:
        home.render(on_connect=on_connect)
        home_ui.button.call_args.kwargs["on_click"]()

    init_db.assert_called_once_with("/tmp/test.db")
    home_ui.notify.assert_called_once_with(
        "Connected to database: /tmp/test.db", type="positive"
    )
    on_connect.assert_called_once_with()


def test_home_connect_failure(home_ui: MagicMock) -> None:
    on_connect = MagicMock()
    home_ui.input.return_value.classes.return_value.value = "/tmp/test.db"

    with patch.object(
        home.database, "init_db", side_effect=OSError("DB Error")
    ) as init_db:
        home.render(on_connect=on_connect)
        home_ui.button.call_args.kwargs["on_click"]()

    init_db.assert_called_once_with("/tmp/test.db")
    home_ui.notify.assert_called_once_with(
        "Error connecting to database: DB Error", type="negative"
    )
    on_connect.assert_not_called()
