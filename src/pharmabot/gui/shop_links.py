from nicegui import ui


def add_shop_link_slot(table: ui.table, column: str = "pharmacy") -> None:
    table.add_slot(
        f"body-cell-{column}",
        """
        <q-td :props="props">
            <a v-if="props.row.shop_url" :href="props.row.shop_url"
               target="_blank" rel="noopener noreferrer" class="text-primary underline">
                {{ props.value }}
            </a>
            <span v-else>{{ props.value }}</span>
        </q-td>
        """,
    )
