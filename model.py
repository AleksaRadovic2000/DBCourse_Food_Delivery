"""Rules and input shared by the two database adapters."""
from datetime import datetime, timezone
from hashlib import sha256
import json
import re


STATES = ("placed", "preparing", "on_the_way", "delivered")
MAX_LINES = 20
PAGE_SIZE = 20


class Rejected(Exception):
    """An expected business refusal, distinct from a database failure."""


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("IDs must contain 1–64 letters, digits, underscores or hyphens")
    return value


def placement(order_id, customer_id, restaurant_id, quantities):
    for value in (order_id, customer_id, restaurant_id):
        identifier(value)
    if not 1 <= len(quantities) <= MAX_LINES:
        raise ValueError("Use 1–20 distinct menu items")
    for item_id, quantity in quantities.items():
        identifier(item_id)
        if type(quantity) is not int or not 1 <= quantity <= 99:
            raise ValueError("Quantities must be integers from 1 to 99")
    lines = sorted(quantities.items())
    digest = sha256(json.dumps([customer_id, restaurant_id, lines]).encode()).hexdigest()
    return lines, digest


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def creation_time(value):
    if value is None:
        return utc_now()
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    if parsed.strftime("%Y-%m-%dT%H:%M:%S.%fZ") != value:
        raise ValueError("Use fixed-width UTC time with six fractional digits")
    return value


def replay_order(order, digest):
    if order["request_hash"] != digest:
        raise Rejected("order_id_reused")
    return order


def order_rows(order_id, customer_id, restaurant_id, lines, menu, digest, now):
    items = []
    for number, (item_id, quantity) in enumerate(lines, 1):
        row = menu.get(item_id)
        if not row or not row["active"]:
            raise Rejected("menu_item_unavailable")
        items.append(dict(order_id=order_id, line_no=number, item_id=item_id,
                          item_name=row["item_name"], price=row["price"], quantity=quantity))
    header = dict(order_id=order_id, customer_id=customer_id, restaurant_id=restaurant_id,
                  created_at=now, order_status="placed", version=0, courier_id="",
                  item_count=len(items), total=sum(i["price"] * i["quantity"] for i in items),
                  request_hash=digest)
    return header, items, status_event(order_id, "placed", 0, now)


def status_event(order_id, target, version, now):
    return dict(order_id=order_id, step=STATES.index(target), order_status=target,
                version=version, changed_at=now)


def validate_transition(order, expected_version, target):
    if order is None:
        raise Rejected("order_missing")
    if order["version"] != expected_version:
        raise Rejected("stale_version")
    step = STATES.index(order["order_status"])
    if step + 1 >= len(STATES) or STATES[step + 1] != target:
        raise Rejected("invalid_transition")
    if target == "on_the_way" and not order["courier_id"]:
        raise Rejected("courier_required")


def assignment_is_replay(order, courier_id):
    if order is None:
        raise Rejected("order_missing")
    if order["courier_id"]:
        if order["courier_id"] == courier_id:
            return True
        raise Rejected("courier_already_assigned")
    if order["order_status"] != "preparing":
        raise Rejected("invalid_assignment_status")
    return False


def page_size(limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("page size must be in 1–100")
    return limit


def validate_transition_input(version, target):
    if type(version) is not int or not 0 <= version <= 4 or target not in STATES[1:]:
        raise ValueError("Invalid version or target status")
