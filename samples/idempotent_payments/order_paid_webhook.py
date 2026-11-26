"""Excerpt from Rex's Shopify orders/paid webhook (Flask)."""

@shopify_webhook_bp.route("/webhook/shopify/order_paid", methods=["POST"])
def shopify_order_paid_webhook():
    # Raw bytes FIRST — verifying against anything Flask has already
    # parsed/re-encoded risks signature mismatches on edge cases (key
    # ordering, unicode escaping). This is also why we don't call
    # request.get_json() until after the HMAC check passes.
    raw_body = request.get_data()  # bytes, not yet parsed

    secret = _webhook_secret()
    supplied = request.headers.get("X-Shopify-Hmac-Sha256", "")

    # Fail CLOSED: an unset secret or a bad/missing signature rejects the
    # request outright, same discipline as the Telegram/TradingView
    # webhooks app.py already documents.
    if not _verify_shopify_hmac(raw_body, supplied, secret):
        logger.warning("shopify_webhook: rejected order_paid request with bad/missing/unset HMAC signature")
        return jsonify({"ok": False, "error": "unauthorized"}), 403

    order = request.get_json(silent=True) or {}
    shopify_order_id = order.get("id")
    if not shopify_order_id:
        logger.warning("shopify_webhook: order_paid payload had no order id")
        return jsonify({"ok": False, "error": "missing order id"}), 400

    from services import digital_product_service

    customer_email = (
        order.get("email")
        or (order.get("customer") or {}).get("email")
        or ""
    )

    line_items = order.get("line_items") or []
    issued = []
    already = 0
    failed = []
    in_progress = []
    for index, item in enumerate(line_items):
        shopify_product_id = item.get("product_id")
        product = digital_product_service.get_product_by_shopify_id(shopify_product_id)
        if product is None:
            # Not one of ours (or belongs to the physical-dropship catalog,
            # which never sets shopify_product_id on a digital_products
            # row) — skip silently, this webhook is shared infrastructure,
            # not a sign of an error.
            continue

        # Shopify always sends a line item id. The index fallback keeps a
        # malformed payload stable across redeliveries of the same body.
        line_item_id = item.get("id") or f"idx-{index}"
        try:
            result = digital_product_service.fulfill_line_item(
                product["id"],
                shopify_order_id=shopify_order_id,
                line_item_id=line_item_id,
                customer_email=customer_email,
                amount_cents=digital_product_service.price_to_cents(item.get("price")),
            )
        except Exception as exc:
            logger.exception(
                "shopify_webhook: failed to issue entitlement for product_id=%s order=%s line_item=%s",
                product["id"], shopify_order_id, line_item_id,
            )
            failed.append(product["name"])
            _notify_failure(shopify_order_id, product["name"], customer_email, exc)
            continue

        if result["status"] == "already_fulfilled":
            already += 1
            continue
        if result["status"] == "in_progress":
            in_progress.append(product["name"])
            continue

        download_url = _build_download_url(result["download_token"])
        issued.append({
            "product_id": product["id"],
            "product_name": product["name"],
            "order_id": result["order_id"],
            "download_url": download_url,
        })
        _deliver_download_link(customer_email, product["name"], download_url, shopify_order_id)

    if failed:
        # Non-2xx makes Shopify redeliver; items already fulfilled are
        # skipped then, so only the failed ones are retried.
        return jsonify({"ok": False, "issued": issued, "failed": failed}), 500
    if in_progress:
        return jsonify({"ok": False, "issued": issued, "in_progress": in_progress}), 503

    if not issued and not already:
        logger.info("shopify_webhook: order %s had no matching digital products, nothing to do", shopify_order_id)

    return jsonify({"ok": True, "issued": issued, "already_fulfilled": already}), 200


def _notify_failure(shopify_order_id, product_name: str, customer_email: str, exc: Exception) -> None:
    """Make a stuck sale visible in the Control Hub, not just in the logs."""
    try:
        from services import notification_service
        notification_service.notify(
            f"Order {shopify_order_id}: couldn't issue the download for {product_name} "
            f"(customer: {customer_email or 'no email on order'}). Shopify will retry; "
            f"if this keeps appearing, check the logs. Error: {type(exc).__name__}",
            title="Rex Commerce: sale needs attention",
            tags=["error"],
            force=True,
        )
    except Exception:
        logger.exception("shopify_webhook: failure notification also failed")

