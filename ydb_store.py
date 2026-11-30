"""YDB adapter using parameterized YQL and serializable transactions."""
from contextlib import ExitStack
import json

import ydb

from model import (PAGE_SIZE, STATES, Rejected, assignment_is_replay, creation_time, identifier,
                   order_rows, page_size, placement, replay_order, status_event,
                   utc_now, validate_transition, validate_transition_input)

SCHEMA = {
    "restaurants": ("restaurant_id:Utf8 restaurant_name:Utf8", "restaurant_id"),
    "customers": ("customer_id:Utf8 customer_name:Utf8", "customer_id"),
    "couriers": ("courier_id:Utf8 courier_name:Utf8", "courier_id"),
    "menu": ("restaurant_id:Utf8 item_id:Utf8 item_name:Utf8 price:Uint64 active:Bool", "restaurant_id, item_id"),
    "orders": ("order_id:Utf8 customer_id:Utf8 restaurant_id:Utf8 created_at:Utf8 order_status:Utf8 "
               "version:Uint64 courier_id:Utf8 item_count:Uint64 total:Uint64 request_hash:Utf8", "order_id"),
    "lines": ("order_id:Utf8 line_no:Uint64 item_id:Utf8 item_name:Utf8 price:Uint64 quantity:Uint64",
              "order_id, line_no"),
    "history": ("order_id:Utf8 step:Uint64 order_status:Utf8 version:Uint64 changed_at:Utf8", "order_id, step"),
    "kitchen": ("restaurant_id:Utf8 created_at:Utf8 order_id:Utf8 order_status:Utf8 total:Uint64",
                "restaurant_id, created_at, order_id"),
    "active": ("courier_id:Utf8 created_at:Utf8 order_id:Utf8 restaurant_id:Utf8 order_status:Utf8",
               "courier_id, created_at, order_id"),
}
RETRY = ydb.RetrySettings(max_retries=6, idempotent=True)


def params(**values):
    # Explicit typed values preserve Uint64 for key ranges, quantities and LIMIT.
    types = {str: ydb.PrimitiveType.Utf8, int: ydb.PrimitiveType.Uint64, bool: ydb.PrimitiveType.Bool}
    return {"$" + name: ydb.TypedValue(value, types[type(value)]) for name, value in values.items()}


class YDB:
    def __init__(self, endpoint="grpc://localhost:2136", namespace="FoodCourse", database="/local"):
        if endpoint not in {"grpc://localhost:2136", "grpc://localhost:12136",
                            "grpc://127.0.0.1:2136", "grpc://127.0.0.1:12136"}:
            raise ValueError("Use a supported local YDB endpoint")
        self.namespace = identifier(namespace)
        self.observe = lambda event: None
        self.stack = ExitStack()
        try:
            driver = self.stack.enter_context(ydb.Driver(endpoint=endpoint, database=database))
            driver.wait(timeout=12, fail_fast=True)
            self.pool = self.stack.enter_context(ydb.QuerySessionPool(driver, size=48))
        except BaseException:
            self.stack.close()
            raise

    def close(self):
        self.stack.close()

    def table(self, name):
        return f"`{self.namespace}_{name}`"

    def create(self):
        for table, (spec, key) in SCHEMA.items():
            fields = [f"`{name}` {kind} NOT NULL" for name, kind in (f.split(":") for f in spec.split())]
            if table == "orders":
                fields.append("INDEX idx_customer GLOBAL SYNC ON (customer_id, created_at, order_id) "
                              "COVER (restaurant_id, order_status, total)")
            fields.append(f"PRIMARY KEY ({key})")
            self._read(f"CREATE TABLE {self.table(table)} ({', '.join(fields)});")

    def drop(self):
        for table in reversed(SCHEMA):
            self._read(f"DROP TABLE IF EXISTS {self.table(table)};")

    def seed(self, table, rows):
        for start in range(0, len(rows), 100):
            self._insert(None, table, rows[start:start + 100])

    def _read(self, sql, **values):
        result = self.pool.execute_with_retries(sql, params(**values), retry_settings=RETRY)
        return [dict(row) for part in result for row in part.rows]

    def _run(self, tx, sql, **values):
        if tx is None:
            return self._read(sql, **values)
        with tx.execute(sql, params(**values)) as results:
            return [dict(row) for part in results for row in part.rows]

    def _tx(self, action, mode=None):
        attempts = 0

        def run(session):
            nonlocal attempts
            if attempts:
                self.observe(("retry",))
            attempts += 1
            with session.transaction(mode or ydb.QuerySerializableReadWrite()) as tx:
                tx.begin()
                try:
                    result = action(tx)
                    tx.commit()
                    return result
                except BaseException:
                    try:
                        tx.rollback()
                    except ydb.Error:
                        # A server-aborted transaction may already be closed.
                        pass
                    raise

        settings = ydb.RetrySettings(max_retries=6, idempotent=True,
                                     on_ydb_error_callback=lambda error: self.observe(
                                         ("retryable", type(error).__name__)))
        return self.pool.retry_operation_sync(run, settings)

    def _insert(self, tx, table, rows):
        cols = list(rows[0])
        tuples = ["(" + ", ".join(f"${col}_{i}" for col in cols) + ")" for i in range(len(rows))]
        values = {f"{col}_{i}": row[col] for i, row in enumerate(rows) for col in cols}
        columns = ", ".join(f"`{col}`" for col in cols)
        self._run(tx, f"INSERT INTO {self.table(table)} ({columns}) VALUES {', '.join(tuples)};", **values)

    def _one(self, tx, table, **values):
        where = " AND ".join(f"`{col}` = ${col}" for col in values)
        rows = self._run(tx, f"SELECT * FROM {self.table(table)} WHERE {where};", **values)
        return rows[0] if rows else None

    def restaurant_menu(self, restaurant_id):
        """1. Restaurant lookup and menu prefix range in a shared snapshot."""
        restaurant_id = identifier(restaurant_id)

        def read(tx):
            rest = self._one(tx, "restaurants", restaurant_id=restaurant_id)
            if rest is None:
                return None
            menu = self._run(tx, f"SELECT * FROM {self.table('menu')} WHERE restaurant_id = $r ORDER BY item_id;",
                             r=restaurant_id)
            return rest, menu

        return self._tx(read, ydb.QuerySnapshotReadOnly())

    def place_order(self, order_id, customer_id, restaurant_id, quantities, *, now=None):
        """2. Validate menu snapshots and commit header, lines, history and kitchen row."""
        lines, digest = placement(order_id, customer_id, restaurant_id, quantities)
        now = creation_time(now)

        def write(tx):
            existing = self._one(tx, "orders", order_id=order_id)
            if existing:
                return replay_order(existing, digest)
            if not self._one(tx, "customers", customer_id=customer_id) or not self._one(
                    tx, "restaurants", restaurant_id=restaurant_id):
                raise Rejected("customer_or_restaurant_missing")
            bindings = {f"m{i}": item_id for i, (item_id, _) in enumerate(lines)}
            placeholders = ", ".join("$" + p for p in bindings)
            menu = self._run(tx, f"SELECT * FROM {self.table('menu')} WHERE restaurant_id = $r "
                                 f"AND item_id IN ({placeholders});", r=restaurant_id, **bindings)
            header, items, event = order_rows(order_id, customer_id, restaurant_id, lines,
                                             {r["item_id"]: r for r in menu}, digest, now)
            self._insert(tx, "orders", [header])
            self._insert(tx, "lines", items)
            self._insert(tx, "history", [event])
            self._insert(tx, "kitchen", [{col: header[col] for col in SCHEMA["kitchen"][1].split(", ")}
                                        | {"order_status": "placed", "total": header["total"]}])
            return header

        return self._tx(write)

    def _list_query(self, table, columns, owner, value, limit, cursor, *, reverse=False, index=""):
        direction, op = ("DESC", "<") if reverse else ("ASC", ">")
        bindings = dict(owner=value, limit=page_size(limit) + 1)
        where = f"{owner} = $owner"
        if cursor:
            timestamp, order_id = cursor
            bindings.update(timestamp=timestamp, order_id=identifier(order_id))
            where += f" AND (created_at, order_id) {op} ($timestamp, $order_id)"
        sql = (f"SELECT {columns} FROM {self.table(table)} {index} WHERE {where} "
               f"ORDER BY created_at {direction}, order_id {direction} LIMIT $limit;")
        return sql, bindings

    def _list(self, *args, **kwargs):
        sql, bindings = self._list_query(*args, **kwargs)
        rows = self._read(sql, **bindings)
        if len(rows) < bindings["limit"]:
            return rows, None
        last = rows[-2]
        return rows[:-1], (last["created_at"], last["order_id"])

    def recent_orders(self, customer_id, limit=PAGE_SIZE, cursor=None):
        """3. One page through the synchronous covering customer index."""
        return self._list("orders", "order_id, restaurant_id, created_at, order_status, total",
                          "customer_id", identifier(customer_id), limit, cursor,
                          reverse=True, index="VIEW idx_customer")

    def _update(self, tx, table, conditions, **values):
        sets = ", ".join(f"`{col}` = ${col}" for col in values)
        where = " AND ".join(f"`{col}` = $key_{col}" for col in conditions)
        self._run(tx, f"UPDATE {self.table(table)} SET {sets} WHERE {where};",
                  **values, **{f"key_{col}": val for col, val in conditions.items()})

    def change_status(self, order_id, expected_version, target):
        """4. Commit status, corresponding history, and open queue changes together."""
        order_id = identifier(order_id)
        validate_transition_input(expected_version, target)
        event = status_event(order_id, target, expected_version + 1, utc_now())

        def write(tx):
            order = self._one(tx, "orders", order_id=order_id)
            previous = self._one(tx, "history", order_id=order_id, step=STATES.index(target))
            if previous and previous["version"] == expected_version + 1:
                return previous
            validate_transition(order, expected_version, target)
            self._update(tx, "orders", {"order_id": order_id}, order_status=target, version=expected_version + 1)
            self._insert(tx, "history", [event])
            self._update_open_rows(tx, order, target)
            return event

        return self._tx(write)

    def _update_open_rows(self, tx, order, target):
        tables = {"kitchen": "restaurant_id"}
        if order["courier_id"]:
            tables["active"] = "courier_id"
        for table, owner in tables.items():
            keys = {field: order[field] for field in (owner, "created_at", "order_id")}
            if target == "delivered":
                self._run(tx, f"DELETE FROM {self.table(table)} WHERE `{owner}` = $owner "
                              "AND created_at = $created_at AND order_id = $order_id;",
                          owner=keys[owner], created_at=keys["created_at"], order_id=keys["order_id"])
            else:
                self._update(tx, table, keys, order_status=target)

    def order_details(self, order_id):
        """5. Header, lines and status events in the same read-only snapshot."""
        order_id = identifier(order_id)

        def read(tx):
            order = self._one(tx, "orders", order_id=order_id)
            if order is None:
                return None
            lines = self._run(tx, f"SELECT * FROM {self.table('lines')} WHERE order_id = $o ORDER BY line_no;",
                              o=order_id)
            history = self._run(tx, f"SELECT * FROM {self.table('history')} WHERE order_id = $o ORDER BY step;",
                                o=order_id)
            return order, lines, history

        return self._tx(read, ydb.QuerySnapshotReadOnly())

    def kitchen_queue(self, restaurant_id, limit=PAGE_SIZE, cursor=None):
        """6. Range in table containing only open orders."""
        return self._list("kitchen", "order_id, created_at, order_status, total",
                          "restaurant_id", identifier(restaurant_id), limit, cursor)

    def assign_courier(self, order_id, courier_id):
        """7a. Assign and insert active row in one serializable transaction."""
        order_id, courier_id = identifier(order_id), identifier(courier_id)

        def write(tx):
            order = self._one(tx, "orders", order_id=order_id)
            if assignment_is_replay(order, courier_id):
                return courier_id
            if not self._one(tx, "couriers", courier_id=courier_id):
                raise Rejected("courier_missing")
            self._update(tx, "orders", {"order_id": order_id}, courier_id=courier_id, version=order["version"] + 1)
            self._insert(tx, "active", [{"courier_id": courier_id, **{
                col: order[col] for col in ("order_id", "created_at", "restaurant_id", "order_status")}}])
            return courier_id

        return self._tx(write)

    def courier_orders(self, courier_id, limit=PAGE_SIZE, cursor=None):
        """7b. Range in table containing only active assignments."""
        return self._list("active", "order_id, restaurant_id, created_at, order_status",
                          "courier_id", identifier(courier_id), limit, cursor)

    def explain(self, sql, **values):
        return self.pool.retry_operation_sync(lambda session: json.loads(session.explain(sql, params(**values))))
