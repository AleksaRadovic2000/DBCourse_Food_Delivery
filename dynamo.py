"""DynamoDB Local adapter with the seven course access patterns."""
from decimal import Decimal
import random
import time

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

from model import (PAGE_SIZE, STATES, Rejected, assignment_is_replay, creation_time, identifier,
                   order_rows, page_size, placement, replay_order, status_event,
                   utc_now, validate_transition, validate_transition_input)

BASE = ("PK", "SK")
INDEXES = {
    "GSI1": ("order_id", "restaurant_id", "created_at", "order_status", "total"),
    "GSI2": ("order_id", "created_at", "order_status", "total"),
    "GSI3": ("order_id", "restaurant_id", "created_at", "order_status"),
}
RETRYABLE = {"TransactionConflict", "TransactionConflictException", "ProvisionedThroughputExceeded",
             "ProvisionedThroughputExceededException", "ThrottlingError", "ThrottlingException",
             "RequestLimitExceeded", "InternalServerError", "TransactionInProgressException"}
NETWORK_ERRORS = (ConnectionClosedError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError)
SER, DES = TypeSerializer(), TypeDeserializer()


def encode(values):
    return {k: SER.serialize(v) for k, v in values.items()}


def decode(values):
    decoded = {k: DES.deserialize(v) for k, v in values.items() if k not in BASE and not k.startswith("GSI")}
    # All numeric fields in this schema are quantities, money in minor units or counters.
    return {k: int(v) if isinstance(v, Decimal) else v for k, v in decoded.items()}


def key(kind, ident, sort="META"):
    return dict(PK=f"{kind}#{identifier(ident)}", SK=sort)


def order_key(order_id):
    return key("ORDER", order_id)


class Dynamo:
    def __init__(self, endpoint="http://127.0.0.1:8000", namespace="FoodCourse"):
        if endpoint not in {"http://localhost:8000", "http://localhost:18000",
                            "http://127.0.0.1:8000", "http://127.0.0.1:18000"}:
            raise ValueError("Use a supported DynamoDB Local endpoint")
        self.table = identifier(namespace)
        self.client = boto3.client("dynamodb", endpoint_url=endpoint, region_name="eu-central-1",
                                  aws_access_key_id="local", aws_secret_access_key="local",
                                  config=Config(connect_timeout=2, read_timeout=5, max_pool_connections=64,
                                                retries={"total_max_attempts": 1}))
        self.observe = lambda event: None
        self.write = self.client.transact_write_items

    def create(self):
        def keys(pk, sk):
            return [{"AttributeName": pk, "KeyType": "HASH"}, {"AttributeName": sk, "KeyType": "RANGE"}]

        attrs = [*BASE, *(f"{idx}{part}" for idx in INDEXES for part in ("PK", "SK"))]
        self.client.create_table(TableName=self.table, BillingMode="PAY_PER_REQUEST",
                                 AttributeDefinitions=[dict(AttributeName=a, AttributeType="S") for a in attrs],
                                 KeySchema=keys(*BASE), GlobalSecondaryIndexes=[
                                     dict(IndexName=idx, KeySchema=keys(f"{idx}PK", f"{idx}SK"),
                                          Projection=dict(ProjectionType="INCLUDE", NonKeyAttributes=list(cols)))
                                     for idx, cols in INDEXES.items()])
        self.client.get_waiter("table_exists").wait(TableName=self.table)

    def drop(self):
        try:
            self._retry(lambda: self.client.delete_table(TableName=self.table))
        except self.client.exceptions.ResourceNotFoundException:
            return
        self.client.get_waiter("table_not_exists").wait(TableName=self.table)

    def seed(self, table, rows):
        kinds = {"restaurants": ("REST", "restaurant_id"), "customers": ("CUSTOMER", "customer_id"),
                 "couriers": ("COURIER", "courier_id"), "menu": ("REST", "restaurant_id")}
        kind, field = kinds[table]
        for start in range(0, len(rows), 25):
            request = {self.table: [
                {"PutRequest": {"Item": encode({**key(kind, r[field], "MENU#" + r["item_id"]
                                                     if table == "menu" else "META"), **r})}}
                for r in rows[start:start + 25]]}
            for attempt in range(7):
                request = self.client.batch_write_item(RequestItems=request)["UnprocessedItems"]
                if not request:
                    break
                time.sleep(random.uniform(0, 0.01 * 2**attempt))
            else:
                raise RuntimeError("Unprocessed seed items remain")

    def _get(self, k):
        raw = self.client.get_item(TableName=self.table, Key=encode(k), ConsistentRead=True).get("Item")
        return decode(raw) if raw else None

    def _query(self, pk, *, index=None, reverse=False, limit=None, cursor=None):
        partition = f"{index}PK" if index else "PK"
        args = dict(TableName=self.table, KeyConditionExpression=f"{partition} = :pk",
                    ExpressionAttributeValues=encode({":pk": pk}), ScanIndexForward=not reverse,
                    ReturnConsumedCapacity="INDEXES")
        if index:
            args["IndexName"] = index
        else:
            args["ConsistentRead"] = True
        if limit is not None:
            args["Limit"] = page_size(limit)
        if cursor:
            args["ExclusiveStartKey"] = cursor
        rows = []
        while True:
            response = self._retry(lambda: self.client.query(**args))
            self.observe(("query", index or "base", response["Count"], response["ScannedCount"],
                          response["ConsumedCapacity"]))
            rows.extend(response["Items"])
            last = response.get("LastEvaluatedKey")
            if limit is not None or not last:
                return rows, last
            args["ExclusiveStartKey"] = last

    def _action(self, action, **values):
        return {action: dict(TableName=self.table, **values)}

    def _insert(self, k, row):
        return self._action("Put", Item=encode({**k, **row}), ConditionExpression="attribute_not_exists(PK)")

    def _check(self, k, condition="attribute_exists(PK)", **kwargs):
        return self._action("ConditionCheck", Key=encode(k), ConditionExpression=condition, **kwargs)

    def _transact(self, actions):
        try:
            response = self.write(TransactItems=actions, ReturnConsumedCapacity="INDEXES")
            self.observe(("write", response["ConsumedCapacity"]))
            return True
        except ClientError as error:
            code = error.response["Error"]["Code"]
            reasons = {r.get("Code") for r in error.response.get("CancellationReasons", [])}
            if reasons.intersection(RETRYABLE) or code in RETRYABLE:
                self.observe(("retryable", code, sorted(str(r) for r in reasons)))
            elif code == "TransactionCanceledException" and "ConditionalCheckFailed" in reasons:
                self.observe(("condition",))
            else:
                raise
        except NETWORK_ERRORS as error:
            self.observe(("retryable", type(error).__name__))
        return False

    def _retry(self, operation):
        for attempt in range(7):
            if attempt:
                self.observe(("retry",))
                time.sleep(random.uniform(0, 0.01 * 2**(attempt - 1)))
            try:
                result = operation()
                if result is not None:
                    return result
            except NETWORK_ERRORS:
                continue
        raise RuntimeError("DynamoDB transaction retry budget exhausted")

    def restaurant_menu(self, restaurant_id):
        """1. Restaurant and menu in one item collection."""
        rows, _ = self._query(key("REST", restaurant_id)["PK"])
        restaurants = [decode(r) for r in rows if r["SK"]["S"] == "META"]
        return (restaurants[0], [decode(r) for r in rows if r["SK"]["S"].startswith("MENU#")]) if restaurants else None

    def place_order(self, order_id, customer_id, restaurant_id, quantities, *, now=None):
        """2. Validate menu snapshots and atomically insert order, lines and first event."""
        lines, digest = placement(order_id, customer_id, restaurant_id, quantities)
        now = creation_time(now)
        k = order_key(order_id)

        def attempt():
            existing = self._get(k)
            if existing:
                return replay_order(existing, digest)
            if not self._get(key("CUSTOMER", customer_id)) or not self._get(key("REST", restaurant_id)):
                raise Rejected("customer_or_restaurant_missing")
            menu_keys = {i: key("REST", restaurant_id, f"MENU#{i}") for i, _ in lines}
            header, items, event = order_rows(order_id, customer_id, restaurant_id, lines,
                                             {i: self._get(mk) for i, mk in menu_keys.items()}, digest, now)
            sort = f"{now}#{order_id}"
            actions = [self._insert(k, {**header, "GSI1PK": f"CUSTOMER#{customer_id}", "GSI1SK": sort,
                                        "GSI2PK": f"REST#{restaurant_id}", "GSI2SK": sort}),
                       self._insert({**k, "SK": "STATUS#00"}, event),
                       self._check(key("CUSTOMER", customer_id)), self._check(key("REST", restaurant_id))]
            for item in items:
                actions.append(self._check(menu_keys[item["item_id"]], "#n = :name AND #p = :price AND active = :yes",
                                           ExpressionAttributeNames={"#n": "item_name", "#p": "price"},
                                           ExpressionAttributeValues=encode({":name": item["item_name"],
                                                                            ":price": item["price"], ":yes": True})))
                actions.append(self._insert({**k, "SK": f"ITEM#{item['line_no']:02d}"}, item))
            return header if self._transact(actions) else None

        return self._retry(attempt)

    def _list(self, idx, pk, limit, cursor, reverse=False):
        rows, next_cursor = self._query(pk, index=idx, reverse=reverse, limit=limit, cursor=cursor)
        return [decode(row) for row in rows], next_cursor

    def recent_orders(self, customer_id, limit=PAGE_SIZE, cursor=None):
        """3. One page of customer orders, newest first."""
        return self._list("GSI1", f"CUSTOMER#{identifier(customer_id)}", limit, cursor, reverse=True)

    def _change(self, k, sets, conditions, remove=()):
        names = {f"#f{i}": name for i, name in enumerate(dict.fromkeys([*sets, *conditions, *remove]))}
        aliases = {v: k for k, v in names.items()}
        values = {f":set{i}": value for i, value in enumerate(sets.values())}
        values.update({f":old{i}": value for i, value in enumerate(conditions.values())})
        update = "SET " + ", ".join(f"{aliases[field]} = :set{i}" for i, field in enumerate(sets))
        if remove:
            update += " REMOVE " + ", ".join(aliases[field] for field in remove)
        condition = " AND ".join(f"{aliases[field]} = :old{i}" for i, field in enumerate(conditions))
        return self._action("Update", Key=encode(k), UpdateExpression=update, ConditionExpression=condition,
                            ExpressionAttributeNames=names, ExpressionAttributeValues=encode(values))

    def change_status(self, order_id, expected_version, target):
        """4. Compare version, change the status and append exactly one event."""
        k = order_key(order_id)
        now = utc_now()
        validate_transition_input(expected_version, target)

        def attempt():
            order = self._get(k)
            step = STATES.index(target)
            event_key = {**k, "SK": f"STATUS#{step:02d}"}
            existing = self._get(event_key)
            if existing and existing["version"] == expected_version + 1:
                return existing
            validate_transition(order, expected_version, target)
            event = status_event(order_id, target, expected_version + 1, now)
            remove = ("GSI2PK", "GSI2SK", "GSI3PK", "GSI3SK") if target == "delivered" else ()
            actions = [self._change(k, {"order_status": target, "version": expected_version + 1},
                                    {"version": expected_version, "order_status": order["order_status"]}, remove),
                       self._insert(event_key, event)]
            return event if self._transact(actions) else None

        return self._retry(attempt)

    def order_details(self, order_id):
        """5. Materialize a serializable order snapshot using the bounded collection."""
        k = order_key(order_id)
        header, = self._retry(lambda: (self._get(k),))
        if not header:
            return None
        pending = [k, *({**k, "SK": f"ITEM#{i:02d}"} for i in range(1, int(header["item_count"]) + 1)),
                   *({**k, "SK": f"STATUS#{i:02d}"} for i in range(4))]

        def attempt():
            try:
                response = self.client.transact_get_items(
                    TransactItems=[self._action("Get", Key=encode(item_key)) for item_key in pending],
                    ReturnConsumedCapacity="TOTAL")
            except ClientError as error:
                if error.response["Error"]["Code"] not in RETRYABLE | {"TransactionCanceledException"}:
                    raise
                return None
            self.observe(("details", len(pending), response["ConsumedCapacity"]))
            rows = [decode(row["Item"]) if "Item" in row else None for row in response["Responses"]]
            count = int(header["item_count"])
            return rows[0], rows[1:1 + count], [r for r in rows[1 + count:] if r is not None]

        return self._retry(attempt)

    def kitchen_queue(self, restaurant_id, limit=PAGE_SIZE, cursor=None):
        """6. Sparse queue of open orders, oldest first."""
        return self._list("GSI2", f"REST#{identifier(restaurant_id)}", limit, cursor)

    def assign_courier(self, order_id, courier_id):
        """7a. Assign one courier and add active index keys in the same transaction."""
        k, courier_key = order_key(order_id), key("COURIER", courier_id)

        def attempt():
            order = self._get(k)
            if assignment_is_replay(order, courier_id):
                return courier_id
            if not self._get(courier_key):
                raise Rejected("courier_missing")
            actions = [self._check(courier_key), self._change(
                k, {"courier_id": courier_id, "version": int(order["version"]) + 1,
                    "GSI3PK": courier_key["PK"], "GSI3SK": f"{order['created_at']}#{order_id}"},
                {"courier_id": "", "version": order["version"], "order_status": "preparing"})]
            return courier_id if self._transact(actions) else None

        return self._retry(attempt)

    def courier_orders(self, courier_id, limit=PAGE_SIZE, cursor=None):
        """7b. Sparse list of the courier's active orders."""
        return self._list("GSI3", f"COURIER#{identifier(courier_id)}", limit, cursor)


