from collections.abc import Callable

import pandas as pd
import streamlit as st

from order_book_simulator.common.models import OrderStatus
from order_book_simulator.ui.components.api_client import (
    cancel_order,
    get_order,
    get_orders,
)
from order_book_simulator.ui.components.utils import format_timestamp

CANCELLABLE_STATUSES = frozenset(
    {OrderStatus.PENDING.value, OrderStatus.PARTIALLY_FILLED.value}
)


def display_order_blotter() -> None:
    """Display order status lookup, filtered blotter table, and cancel controls."""
    st.header("Order Blotter")

    # Single-order status lookup section.
    st.subheader("Order Status Lookup")
    lookup_col1, lookup_col2 = st.columns([3, 1])
    with lookup_col1:
        default_order_id = str(st.session_state.get("last_submitted_order_id") or "")
        lookup_order_id = (
            st.text_input(
                "Order ID",
                value=default_order_id,
                placeholder="Enter order UUID",
                key="blotter_lookup_order_id",
            )
            or ""
        ).strip()
    with lookup_col2:
        st.write("")
        lookup_clicked = st.button("Look Up Order", key="blotter_lookup_btn")

    if lookup_clicked and lookup_order_id:
        order_detail = get_order(lookup_order_id)
        if order_detail:
            st.session_state.looked_up_order = order_detail
        else:
            st.session_state.pop("looked_up_order", None)

    looked_up = st.session_state.get("looked_up_order")
    if isinstance(looked_up, dict) and (
        not lookup_order_id or looked_up.get("order_id") == lookup_order_id
    ):
        metric_col1, metric_col2, metric_col3, metric_col4 = st.columns(4)
        with metric_col1:
            st.metric("Status", looked_up.get("status", "N/A"))
        with metric_col2:
            st.metric("Ticker", looked_up.get("ticker", "N/A"))
        with metric_col3:
            st.metric(
                "Filled / Qty",
                f"{looked_up.get('filled_quantity', '0')} / "
                f"{looked_up.get('quantity', '0')}",
            )
        with metric_col4:
            st.metric("Time in Force", looked_up.get("time_in_force") or "N/A")

        if looked_up.get("rejection_reason"):
            st.error(f"Rejection reason: {looked_up['rejection_reason']}")

        if looked_up.get("status") in CANCELLABLE_STATUSES and st.button(
            "Cancel Looked-Up Order", key="blotter_cancel_lookup_btn"
        ):
            cancel_result = cancel_order(
                looked_up["order_id"],
                looked_up["ticker"],
                stock_id=looked_up.get("stock_id"),
            )
            if cancel_result:
                st.success(f"Cancellation submitted for {looked_up['order_id']}.")

    st.divider()

    # Filtered blotter controls.
    st.subheader("Recent Orders")
    filter_col1, filter_col2, filter_col3, filter_col4 = st.columns(4)
    available_stocks = st.session_state.get(
        "available_stocks", ["AAPL", "MSFT", "GOOGL"]
    )
    with filter_col1:
        ticker_filter = st.selectbox(
            "Ticker",
            ["All", *available_stocks],
            key="blotter_ticker_filter",
        )
    with filter_col2:
        status_filter = st.selectbox(
            "Status",
            ["All", *(status.value for status in OrderStatus)],
            key="blotter_status_filter",
        )
    with filter_col3:
        user_id_filter = (
            st.text_input(
                "User ID (optional)",
                value="",
                placeholder="All users",
                key="blotter_user_id_filter",
            )
            or ""
        ).strip()
    with filter_col4:
        limit = int(
            st.number_input(
                "Limit",
                min_value=1,
                max_value=1000,
                value=100,
                step=10,
                key="blotter_limit",
            )
        )

    blotter_data = get_orders(
        limit=limit,
        user_id=user_id_filter or None,
        ticker=None if ticker_filter == "All" else ticker_filter,
        status=None if status_filter == "All" else status_filter,
    )
    if not blotter_data or "orders" not in blotter_data:
        st.info("No order blotter data available.")
        return

    orders = blotter_data["orders"]
    if not orders:
        st.info("No orders found for the selected filters.")
        return

    df = pd.DataFrame(orders)
    display_columns = [
        col
        for col in [
            "order_id",
            "ticker",
            "side",
            "type",
            "time_in_force",
            "price",
            "quantity",
            "filled_quantity",
            "status",
            "rejection_reason",
            "created_at",
        ]
        if col in df.columns
    ]
    st.dataframe(df[display_columns], use_container_width=True)

    if blotter_data.get("timestamp"):
        st.caption(f"Last updated: {format_timestamp(blotter_data['timestamp'])}")

    cancellable = [o for o in orders if o.get("status") in CANCELLABLE_STATUSES]
    if cancellable:
        st.subheader("Cancel Active Order")
        cancel_options = {
            f"{o['order_id']} ({o['ticker']} {o['side']} {o['quantity']} @ "
            f"{o['price'] or 'MKT'} - {o['status']})": o
            for o in cancellable
        }
        selected_label = st.selectbox(
            "Select Order to Cancel",
            list(cancel_options.keys()),
            key="blotter_cancel_select",
        )
        if st.button("Cancel Selected Order", key="blotter_cancel_selected_btn"):
            selected_order = cancel_options[selected_label]
            result = cancel_order(
                selected_order["order_id"],
                selected_order["ticker"],
                stock_id=selected_order.get("stock_id"),
            )
            if result:
                st.success(f"Cancellation submitted for {selected_order['order_id']}.")


def create_auto_refresh_order_blotter(interval: int) -> Callable:
    """Create an auto-refreshing order blotter fragment.

    Args:
        interval: Refresh interval in seconds.

    Returns:
        The auto-refreshing order blotter Streamlit fragment.
    """

    @st.fragment(run_every=interval)
    def auto_refresh_order_blotter() -> None:
        display_order_blotter()

    return auto_refresh_order_blotter
