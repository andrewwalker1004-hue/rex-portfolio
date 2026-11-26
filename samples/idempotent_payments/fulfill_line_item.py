"""Excerpt from Rex's digital-products service: exactly-once fulfilment of a
paid Shopify line item, safe against webhook redelivery and concurrent
deliveries. Schema migration first, then the fulfilment logic."""

# --- schema (inside the table-init function) ---
    # REX-480: one row per Shopify *line item*, enforced by the database.
    # The old per-order "have we seen this order?" check skipped every
    # redelivery once any row existed, so a half-failed order could never be
    # repaired, and two concurrent deliveries could both pass the check.
    #   line_item_id — Shopify's line item id (the dedupe key, with the order id)
    #   amount_cents — integer money; amount_usd (REAL) is kept for old rows
    #   claimed_at   — set while one delivery is issuing the entitlement, so a
    #                  concurrent delivery backs off instead of issuing a second
    _order_cols = {row[1] for row in c.execute("PRAGMA table_info(digital_orders)").fetchall()}
    if "line_item_id" not in _order_cols:
        c.execute("ALTER TABLE digital_orders ADD COLUMN line_item_id TEXT")
    if "amount_cents" not in _order_cols:
        c.execute("ALTER TABLE digital_orders ADD COLUMN amount_cents INTEGER")
        c.execute(
            "UPDATE digital_orders SET amount_cents = CAST(ROUND(amount_usd * 100) AS INTEGER) "
            "WHERE amount_usd IS NOT NULL"
        )
    if "claimed_at" not in _order_cols:
        c.execute("ALTER TABLE digital_orders ADD COLUMN claimed_at TIMESTAMP")
    # Old rows have line_item_id NULL, and SQLite treats NULLs as distinct in a
    # unique index, so this can't fail on existing data.
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_digital_orders_line_item "
        "ON digital_orders(shopify_order_id, line_item_id)"
    )


# --- fulfilment ---
# REX-480: how long a delivery's claim on a line item lasts. If the worker
# dies mid-issue, a later Shopify redelivery can take over after this.
CLAIM_STALE_SECONDS = 300


def price_to_cents(price: Any) -> Optional[int]:
    """Shopify sends prices as decimal strings ("7.00"). Convert to integer
    cents without going through float, so 0.1 + 0.2 style errors can't creep
    into revenue numbers. Returns None for a missing or unparseable price."""
    if price is None or price == "":
        return None
    try:
        amount = Decimal(str(price))
    except InvalidOperation:
        return None
    if not amount.is_finite():
        return None
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fulfill_line_item(
    product_id: int,
    *,
    shopify_order_id: Any,
    line_item_id: Any,
    customer_email: str,
    amount_cents: Optional[int],
) -> Dict[str, Any]:
    """REX-480: idempotently fulfil one paid Shopify line item.

    Safe to call any number of times for the same (order, line item), from
    concurrent webhook deliveries too. Returns one of:
      {"status": "issued", "order_id", "download_token"}  — this call issued
          the entitlement; the caller must deliver the link now
      {"status": "already_fulfilled", "order_id"}        — an earlier
          delivery already did it; deliver nothing
      {"status": "in_progress", "order_id"}              — another delivery
          holds the claim right now; the caller should ask Shopify to retry
    Raises if issuing the entitlement fails, after releasing the claim so a
    redelivery can try again.
    """
    from services.entitlement_service import issue_entitlement

    order_key, item_key = str(shopify_order_id), str(line_item_id)
    amount_usd = amount_cents / 100 if amount_cents is not None else None

    conn = get_connection()
    try:
        cursor = conn.cursor()
        # The unique index on (shopify_order_id, line_item_id) makes this a
        # no-op for a redelivery, whichever delivery got here first.
        cursor.execute(
            """
            INSERT OR IGNORE INTO digital_orders
                (product_id, shopify_order_id, line_item_id, customer_email,
                 amount_usd, amount_cents, status)
            VALUES (?, ?, ?, ?, ?, ?, 'pending')
            """,
            (product_id, order_key, item_key, customer_email, amount_usd, amount_cents),
        )
        cursor.execute(
            "SELECT id, status FROM digital_orders WHERE shopify_order_id = ? AND line_item_id = ?",
            (order_key, item_key),
        )
        row = cursor.fetchone()
        order_id = row["id"]
        if row["status"] == "fulfilled":
            conn.commit()
            return {"status": "already_fulfilled", "order_id": order_id}
        # Atomic claim: only one delivery can move claimed_at forward while
        # it's empty or stale, so only one ever issues the entitlement.
        cursor.execute(
            """
            UPDATE digital_orders SET claimed_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'pending'
              AND (claimed_at IS NULL OR claimed_at < datetime('now', ?))
            """,
            (order_id, f"-{CLAIM_STALE_SECONDS} seconds"),
        )
        claimed = cursor.rowcount == 1
        conn.commit()
    finally:
        conn.close()

    if not claimed:
        return {"status": "in_progress", "order_id": order_id}

    try:
        token = issue_entitlement(order_id, product_id)
    except Exception:
        _set_order_claim(order_id, fulfilled=False)
        raise

    _set_order_claim(order_id, fulfilled=True)
    return {"status": "issued", "order_id": order_id, "download_token": token}


def _set_order_claim(order_id: int, *, fulfilled: bool) -> None:
    """Clear the claim; mark the row fulfilled when the entitlement exists."""
    conn = get_connection()
    try:
        if fulfilled:
            conn.execute(
                "UPDATE digital_orders SET status = 'fulfilled', claimed_at = NULL, "
                "fulfilled_at = CURRENT_TIMESTAMP WHERE id = ?",
                (order_id,),
            )
        else:
            conn.execute("UPDATE digital_orders SET claimed_at = NULL WHERE id = ?", (order_id,))
        conn.commit()
    finally:
        conn.close()
