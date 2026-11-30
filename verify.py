"""Reproducible local checks, capacity samples, and YDB query plans."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib.metadata import version
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from uuid import uuid4

from botocore.exceptions import ClientError, ReadTimeoutError
import ydb

from dynamo import Dynamo, encode, key, order_key
from model import Rejected, STATES, status_event, utc_now
from ydb_store import YDB


ROOT = Path(__file__).resolve().parent
ENDPOINTS = {"dynamo": "http://127.0.0.1:18000", "ydb": "grpc://localhost:12136"}
BACKENDS = {"dynamo": Dynamo, "ydb": YDB}


def seed(db):
    rows = {
        "restaurants": [dict(restaurant_id=f"r{i:02d}", restaurant_name=f"Restaurant {i}") for i in range(20)],
        "menu": [dict(restaurant_id=f"r{i:02d}", item_id=f"m{j:02d}", item_name=f"Dish {j}",
                      price=500 + j * 25, active=j != 19) for i in range(20) for j in range(20)],
        "customers": [dict(customer_id=f"c{i:02d}", customer_name=f"Customer {i}") for i in range(100)],
        "couriers": [dict(courier_id=f"k{i:02d}", courier_name=f"Courier {i}") for i in range(30)],
    }
    for table, records in rows.items():
        db.seed(table, records)
    return {table: len(records) for table, records in rows.items()}


def place(db, order_id, *, r="r00", c="c00", now=None):
    return db.place_order(order_id, c, r, {"m00": 2, "m01": 1}, now=now)


def finish(db, order_id, courier="k00"):
    db.change_status(order_id, 0, "preparing")
    db.assign_courier(order_id, courier)
    db.change_status(order_id, 2, "on_the_way")
    db.change_status(order_id, 3, "delivered")


def history_seed(db, amount=80):
    def one(i):
        order_id = f"seed{i:03d}"
        place(db, order_id, r="r00" if i < amount // 2 else f"r{1 + i % 19:02d}",
              c=f"c{i % 100:02d}", now=f"2025-01-01T00:{i // 60:02d}:{i % 60:02d}.000000Z")
        finish(db, order_id, f"k{i % 30:02d}")

    with ThreadPoolExecutor(max_workers=8) as workers:
        list(workers.map(one, range(amount)))
    return amount


def race(operation, threads=30):
    gate = threading.Barrier(threads, timeout=15)

    def run(i):
        gate.wait()
        try:
            return operation(i)
        except Rejected as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=threads) as workers:
        return list(workers.map(run, range(threads)))


def reject(expected, fn, *args):
    try:
        fn(*args)
    except Rejected as error:
        assert str(error) == expected, (str(error), expected)
    else:
        raise AssertionError(f"Expected business refusal {expected}")


def all_pages(fn, owner, limit=20):
    cursor = None
    while True:
        rows, cursor = fn(owner, limit, cursor)
        yield from rows
        if not cursor:
            return


def wait_for(predicate, seconds=5):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Read did not converge within the test deadline")


def snapshot(db, order_id, final):
    order, lines, events = db.order_details(order_id)
    assert order["order_status"] == final
    assert order["item_count"] == len(lines) == 2
    assert order["total"] == sum(r["price"] * r["quantity"] for r in lines) == 1525
    assert [r["order_status"] for r in events] == list(STATES[:STATES.index(final) + 1])
    assert [r["version"] for r in events] == [0, 1, 3, 4][:len(events)]
    assert order["version"] >= events[-1]["version"]
    return order


def verify_rollback(db, product):
    order_id = "rollback"
    if product == "dynamo":
        menu_key = key("REST", "r00", "MENU#m00")
        original = db.write

        def set_active(value):
            db.client.update_item(TableName=db.table, Key=encode(menu_key), UpdateExpression="SET #a = :v",
                                  ExpressionAttributeNames={"#a": "active"},
                                  ExpressionAttributeValues=encode({":v": value}))

        def change_before_commit(**request):
            set_active(False)
            return original(**request)

        db.write = change_before_commit
        try:
            reject("menu_item_unavailable", place, db, order_id)
        finally:
            db.write = original
            set_active(True)
        assert not db._query(order_key(order_id)["PK"])[0]
    else:
        sentinel = status_event(order_id, "placed", 0, utc_now())
        db._insert(None, "history", [sentinel])
        try:
            try:
                place(db, order_id)
            except ydb.PreconditionFailed:
                pass
            else:
                raise AssertionError("Duplicate initial event should abort the transaction")
            assert db.order_details(order_id) is None
            assert db._read(f"SELECT * FROM {db.table('history')} WHERE order_id = $id;", id=order_id) == [sentinel]
            assert not db._read(f"SELECT * FROM {db.table('lines')} WHERE order_id = $id;", id=order_id)
        finally:
            db._read(f"DELETE FROM {db.table('history')} WHERE order_id = $id AND step = 0u;", id=order_id)
    assert not any(row["order_id"] == order_id for row in all_pages(db.kitchen_queue, "r00"))


def verify(db, product, events, restart):
    results = {}
    restaurant, menu = db.restaurant_menu("r00")
    assert restaurant["restaurant_id"] == "r00" and len(menu) == 20
    verify_rollback(db, product)
    place(db, "race")
    db.change_status("race", 0, "preparing")
    db.assign_courier("race", "k00")
    db.change_status("race", 2, "on_the_way")
    attempts_before = events.count(("retry",))
    outcomes = race(lambda _: db.change_status("race", 3, "delivered")["changed_at"])
    assert len(set(outcomes)) == 1
    snapshot(db, "race", "delivered")
    results["C1"] = dict(threads=len(outcomes), commits=1, idempotent_responses=len(outcomes) - 1,
                         refusals=0, retries=events.count(("retry",)) - attempts_before)

    reject("menu_item_unavailable", db.place_order, "invalid", "c00", "r00", {"m00": 1, "m19": 1})
    assert db.order_details("invalid") is None
    if product == "dynamo":
        assert not db._query(order_key("invalid")["PK"])[0]
    else:
        for table in ("lines", "history", "kitchen"):
            assert not db._read(f"SELECT order_id FROM {db.table(table)} WHERE order_id = $id;", id="invalid")
    place(db, "rules")
    reject("order_id_reused", db.place_order, "rules", "c00", "r00", {"m00": 1})
    reject("invalid_transition", db.change_status, "rules", 0, "delivered")
    db.change_status("rules", 0, "preparing")
    reject("stale_version", db.change_status, "rules", 0, "on_the_way")
    reject("courier_required", db.change_status, "rules", 1, "on_the_way")
    changed_menu = dict(restaurant_id="r01", item_id="m00", item_name="Changed dish", price=900, active=True)
    if product == "dynamo":
        db.seed("menu", [changed_menu])
    else:
        db._read(f"UPDATE {db.table('menu')} SET price = $price, item_name = $name "
                 "WHERE restaurant_id = $r AND item_id = $i;", price=900, name="Changed dish", r="r01", i="m00")
    snapshot(db, "seed057", "delivered")
    assert db.order_details("seed057")[1][0]["item_name"] == "Dish 0"
    new = place(db, "newprice", r="r01")
    assert new["total"] == 2325
    results["C2"] = dict(partial_rows=0, rollback_after_write_attempt=True,
                         rejected=["menu_item_unavailable", "order_id_reused",
                                                  "invalid_transition", "stale_version", "courier_required"],
                         old_price=500, new_price=900)

    attempts_before = events.count(("retry",))
    assignments = Counter(race(lambda i: db.assign_courier("rules", f"k{i:02d}")))
    winners = assignments.keys() - {"courier_already_assigned"}
    assert len(winners) == 1 and assignments["courier_already_assigned"] == 29
    winner, = winners
    assert assignments[winner] == 1 and snapshot(db, "rules", "preparing")["courier_id"] == winner
    wait_for(lambda: any(r["order_id"] == "rules" for r in all_pages(db.courier_orders, winner)))
    db.change_status("rules", 2, "on_the_way")
    db.change_status("rules", 3, "delivered")
    results["C3"] = dict(winner=winner, winners=1, refusals=29, retries=events.count(("retry",)) - attempts_before)

    wait_for(lambda: [r["order_id"] for r in all_pages(db.kitchen_queue, "r01")] == ["newprice"]
             and not list(all_pages(db.kitchen_queue, "r00")) and not list(all_pages(db.courier_orders, winner)))
    checked = 0
    for i in range(80):
        snapshot(db, f"seed{i:03d}", "delivered")
        checked += 1
    for order_id in ("race", "rules"):
        snapshot(db, order_id, "delivered")
    assert all(not list(all_pages(db.courier_orders, f"k{i:02d}")) for i in range(30))
    assert all(not list(all_pages(db.kitchen_queue, f"r{i:02d}")) for i in range(20) if i != 1)
    results["C4"] = dict(delivered_checked=checked + 2, open_checked=1, active_after_delivery=0)

    missing = Counter()
    delays = []
    for i in range(20):
        order_id = f"fresh{i:02d}"
        place(db, order_id, r="r00", c="c98", now=f"2026-02-01T00:00:{i:02d}.000000Z")
        start = time.perf_counter()
        for label, fn, owner in (("customer", db.recent_orders, "c98"), ("kitchen", db.kitchen_queue, "r00")):
            if not any(r["order_id"] == order_id for r in all_pages(fn, owner)):
                missing[label] += 1
                wait_for(lambda: any(r["order_id"] == order_id for r in all_pages(fn, owner)))
        delays.append((time.perf_counter() - start) * 1000)
        db.change_status(order_id, 0, "preparing")
        db.assign_courier(order_id, f"k{i:02d}")
        if not any(r["order_id"] == order_id for r in all_pages(db.courier_orders, f"k{i:02d}")):
            missing["courier"] += 1
            wait_for(lambda: any(r["order_id"] == order_id for r in all_pages(db.courier_orders, f"k{i:02d}")))
    if product == "ydb":
        assert not missing
    oldest = [f"fresh{i:02d}" for i in range(20)]
    assert [r["order_id"] for r in all_pages(db.kitchen_queue, "r00", 7)] == oldest
    assert [r["order_id"] for r in all_pages(db.recent_orders, "c98", 7)] == oldest[::-1]
    results["C5"] = dict(samples=20, customer_first_misses=missing["customer"],
                         kitchen_first_misses=missing["kitchen"], courier_first_misses=missing["courier"],
                         max_customer_and_kitchen_observation_ms=round(max(delays), 2),
                         paginated_rows=20)

    def claim_order_id(i):
        quantity = 1 + i
        result = db.place_order("sameid", "c00", "r02", {"m00": quantity})
        return f"won_{result['total']}"

    collisions = Counter(race(claim_order_id))
    committed, = collisions.keys() - {"order_id_reused"}
    assert collisions[committed] == 1 and collisions["order_id_reused"] == 29
    order, lines, history = db.order_details("sameid")
    assert len(lines) == len(history) == 1 and f"won_{order['total']}" == committed
    assert order["total"] == lines[0]["price"] * lines[0]["quantity"]
    results["C6"] = dict(winners=1, refusals=29, lines=1, events=1)

    if product == "dynamo":
        original = db.write
        called = False

        def lose_reply(**kwargs):
            nonlocal called
            response = original(**kwargs)
            if not called:
                called = True
                raise ReadTimeoutError(endpoint_url=ENDPOINTS[product])
            return response

        db.write = lose_reply
        try:
            placed_order = place(db, "timeout")
        finally:
            db.write = original
        assert called
    else:
        try:
            place(db, "timeout")
            raise TimeoutError("Injected loss after successful commit")
        except TimeoutError:
            placed_order = place(db, "timeout")
    assert placed_order["order_id"] == "timeout"
    snapshot(db, "timeout", "placed")
    results["F1"] = dict(order_id="timeout", business_effects=1, lines=2, initial_events=1)

    before = events.count(("retry",))
    attempts = 0
    if product == "dynamo":
        original = db.write

        def throttling(**kwargs):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "Injected"}},
                                  "TransactWriteItems")
            return original(**kwargs)

        db.write = throttling
        try:
            place(db, "backoff")
        finally:
            db.write = original
    else:
        def abort_then_commit(tx):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise ydb.Aborted("Injected conflict")
            return db._run(tx, "SELECT 1 AS ok;")

        assert db._tx(abort_then_commit) == [{"ok": 1}]
        place(db, "backoff")
    assert attempts == 3 and events.count(("retry",)) - before == 2
    snapshot(db, "backoff", "placed")
    results["F2"] = dict(attempts=attempts, retries=2, error="Throttling" if product == "dynamo" else "Aborted")

    if restart:
        command = ["docker", "compose", "-f", str(ROOT / "docker-compose.topic2.yml"),
                   "restart", "dynamodb" if product == "dynamo" else "ydb"]
        start = time.perf_counter()
        subprocess.run(command, check=True, capture_output=True, timeout=30)
        while True:
            try:
                assert db.order_details("timeout") is not None
                assert db.order_details("race") is not None
                assert db.order_details("backoff") is not None
                break
            except (ydb.Error, OSError, RuntimeError, ClientError):
                if time.perf_counter() - start >= 30:
                    raise
                time.sleep(0.3)
        recovery_seconds = round(time.perf_counter() - start, 2)
        confirmed_ids = [*(f"seed{i:03d}" for i in range(80)), *(f"fresh{i:02d}" for i in range(20)),
                         "race", "rules", "newprice", "sameid", "timeout", "backoff"]
        assert all(db.order_details(order_id) is not None for order_id in confirmed_ids)
        place(db, "afterrestart")
        snapshot(db, "afterrestart", "placed")
        results["F3"] = dict(confirmed_found=len(confirmed_ids), seconds=recovery_seconds, client_reused=True)
    return results


def evidence(db, product, events):
    if product == "dynamo":
        first = len(events)
        db.kitchen_queue("r00")
        db.recent_orders("c98")
        db.order_details("race")
        params = dict(TableName=db.table, ConsistentRead=True, ReturnConsumedCapacity="TOTAL",
                      FilterExpression="restaurant_id = :r AND order_status <> :closed AND "
                                       "attribute_exists(item_count)",
                      ExpressionAttributeValues=encode({":r": "r00", ":closed": "delivered"}))
        before = {"returned": 0, "evaluated": 0, "capacity": 0}
        while True:
            result = db.client.scan(**params)
            before["returned"] += result["Count"]
            before["evaluated"] += result["ScannedCount"]
            before["capacity"] += result["ConsumedCapacity"]["CapacityUnits"]
            if "LastEvaluatedKey" not in result:
                return {"production_paths": events[first:], "kitchen_scan_baseline": before}
            params["ExclusiveStartKey"] = result["LastEvaluatedKey"]
    queries = {
        "customer": db._list_query("orders", "order_id, restaurant_id, created_at, order_status, total",
                                   "customer_id", "c98", 20, None, reverse=True, index="VIEW idx_customer"),
        "kitchen": db._list_query("kitchen", "order_id, created_at, order_status, total",
                                  "restaurant_id", "r00", 20, None),
        "history": (f"SELECT * FROM {db.table('history')} WHERE order_id = $id ORDER BY step;", {"id": "race"}),
        "kitchen_scan_baseline": (f"SELECT order_id, created_at, order_status, total FROM {db.table('orders')} "
                                  "WHERE restaurant_id = $r AND order_status != $closed "
                                  "ORDER BY created_at, order_id LIMIT 20;",
                                  {"r": "r00", "closed": "delivered"}),
    }
    return {name: db.explain(sql, **values) for name, (sql, values) in queries.items()}


def backend(product, namespace, *, endpoint=None):
    return BACKENDS[product](endpoint or ENDPOINTS[product], namespace)


def run(product, restart, ramp_seconds):
    namespace = f"FoodCourseTest{uuid4().hex[:10]}"
    db = backend(product, namespace)
    try:
        db.create()
        counts = seed(db)
        counts["delivered_orders"] = history_seed(db)
        events = []
        db.observe = events.append
        results = {"product": product, "endpoint": ENDPOINTS[product],
                   "seed": counts, "checks": verify(db, product, events, restart),
                   "query_evidence": evidence(db, product, events),
                   "write_sample": next((e[1] for e in events if e[0] == "write"), None)}
        if ramp_seconds:
            from workload import ramp
            results["ramp"] = ramp(db, ramp_seconds)
        return results
    finally:
        try:
            db.drop()
        finally:
            if product == "ydb":
                db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--product", choices=(*BACKENDS, "both"), default="both")
    parser.add_argument("--restart", action="store_true", help="restart only the isolated project containers")
    parser.add_argument("--ramp-seconds", type=int, default=0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.ramp_seconds < 0:
        parser.error("--ramp-seconds must be nonnegative")
    products = BACKENDS if args.product == "both" else (args.product,)
    report = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "python": sys.version.split()[0],
              "sdk": {pkg: version(pkg) for pkg in ("boto3", "ydb")}, "products": {}}
    for product in products:
        print(f"Running {product}...", file=sys.stderr, flush=True)
        report["products"][product] = run(product, args.restart, args.ramp_seconds)
    rendered = json.dumps(report, indent=2, ensure_ascii=False, default=str)
    if args.output:
        args.output.write_text(rendered + "\n", encoding="utf8")
    else:
        print(rendered)


if __name__ == "__main__":
    main()
