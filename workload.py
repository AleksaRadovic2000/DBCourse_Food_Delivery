"""Open-loop ramp with a reproducible operation mix and bounded pending work."""
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from queue import Empty, SimpleQueue
import random
import threading
import time

from model import Rejected

MIX = {1: 6, 2: 4, 3: 4, 4: 4, 5: 4, 6: 12, 7: 6}


def percentile(values, p):
    return round(sorted(values)[ceil(len(values) * p / 100) - 1], 2) if values else None


def prepare(db, label):
    """Keep mixed writes eligible as the test grows its own workload."""
    changes, assignments = SimpleQueue(), SimpleQueue()
    for i in range(60):
        order_id = f"{label}-warm{i:03d}"
        db.place_order(order_id, f"c{i % 100:02d}", f"r{i % 20:02d}", {"m00": 2, "m01": 1})
        if i % 2:
            db.change_status(order_id, 0, "preparing")
            assignments.put(order_id)
        else:
            changes.put((order_id, 0, "preparing"))
    return changes, assignments


def request(db, profile, seed, index, pattern, changes, assignments):
    rng = random.Random(seed + index)
    r = 0 if pattern == 6 and profile == "skewed" and rng.random() < 0.7 else rng.randrange(20)
    rest, cust, courier = f"r{r:02d}", f"c{rng.randrange(100):02d}", f"k{rng.randrange(30):02d}"
    if pattern == 1:
        db.restaurant_menu(rest)
    elif pattern == 2:
        order_id = f"{profile}-load{index:07d}"
        db.place_order(order_id, cust, rest, {"m00": 2, "m01": 1})
        changes.put((order_id, 0, "preparing"))
    elif pattern == 3:
        db.recent_orders(cust)
    elif pattern == 4:
        order_id, version, target = changes.get_nowait()
        db.change_status(order_id, version, target)
        if target == "preparing":
            assignments.put(order_id)
        elif target == "on_the_way":
            changes.put((order_id, 3, "delivered"))
    elif pattern == 5:
        db.order_details(f"seed{rng.randrange(80):03d}")
    elif pattern == 6:
        db.kitchen_queue(rest)
        return "r00" if r == 0 else "other"
    elif rng.random() < 0.5:
        order_id = assignments.get_nowait()
        db.assign_courier(order_id, courier)
        changes.put((order_id, 2, "on_the_way"))
    else:
        db.courier_orders(courier)
    return "ok"


def step(db, workers, profile, seed, offset, duration, rate, changes, assignments):
    mix = [p for p, count in MIX.items() for _ in range(count)]
    rng = random.Random(seed)
    batch = []
    latencies = defaultdict(list)
    counts, signals = Counter(), Counter()
    pending = deque()
    slots = threading.BoundedSemaphore(128)
    lock = threading.Lock()

    def observe(event):
        if event[0] in {"retry", "retryable", "condition"}:
            with lock:
                signals[event[0]] += 1
                if event[0] == "retryable":
                    signals[str(event[1])] += 1

    def action(index, pattern, due):
        try:
            result = request(db, profile, seed, index, pattern, changes, assignments)
        except Empty:
            result = "no_eligible_order"
        except Rejected:
            result = "business_refusal"
        except Exception as error:
            result = type(error).__name__
        finally:
            slots.release()
        return pattern, result, (time.perf_counter() - due) * 1000

    def gather(future):
        pattern, result, ms = future.result()
        counts[result] += 1
        if result in {"ok", "r00", "other"}:
            latencies[pattern].append(ms)

    db.observe = observe
    try:
        start = time.perf_counter()
        for i in range(duration * rate):
            if not batch:
                batch = mix.copy()
                rng.shuffle(batch)
            due = start + i / rate
            remaining = due - time.perf_counter()
            if remaining > 0:
                time.sleep(remaining)
            while pending and pending[0].done():
                gather(pending.popleft())
            pattern = batch.pop()
            if slots.acquire(blocking=False):
                pending.append(workers.submit(action, offset + i, pattern, due))
            else:
                counts["client_queue_full"] += 1
        for future in pending:
            gather(future)
        elapsed = max(duration, time.perf_counter() - start)
    finally:
        db.observe = lambda event: None

    offered = duration * rate
    successful = sum(len(samples) for samples in latencies.values())
    expected_non_success = counts["business_refusal"] + counts["no_eligible_order"]
    all_latency = [sample for samples in latencies.values() for sample in samples]
    return dict(profile=profile, rate=rate, hold_seconds=duration, offered=offered,
                elapsed_seconds=round(elapsed, 2), throughput=round(successful / elapsed, 2),
                p50_ms=percentile(all_latency, 50), p95_ms=percentile(all_latency, 95),
                p99_ms=percentile(all_latency, 99), kitchen_p95_ms=percentile(latencies[6], 95),
                placement_p99_ms=percentile(latencies[2], 99),
                error_pct=round((offered - successful - expected_non_success) * 100 / offered, 3),
                retries=signals["retry"], counts=dict(counts), signals=dict(signals),
                kitchen_r00_pct=round(100 * counts["r00"] / (counts["r00"] + counts["other"]), 2)
                if counts["r00"] + counts["other"] else None)


def ramp(db, seconds):
    report = []
    with ThreadPoolExecutor(max_workers=32) as workers:
        for profile in ("uniform", "skewed"):
            changes, assignments = prepare(db, profile)
            offset = 0
            for i, rate in enumerate((40, 80, 160, 320), 1):
                print(f"  {profile}: {rate} requests/s for {seconds}s", flush=True)
                report.append(step(db, workers, profile, 2026 + i, offset, seconds, rate, changes, assignments))
                offset += rate * seconds
    return report
