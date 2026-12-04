"""Publish optional monitoring receipts without changing the collection result."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import threading
import uuid


class Attempt:
    def __init__(self, country, product, retailer, source_date, batch_id):
        self.root = os.environ.get("DX_DDAY_RECEIPTS_DIR")
        self.id = uuid.uuid4().hex
        self.data = dict(country=country, product=product.upper(), retailer=retailer,
                         source_date=str(source_date), batch_id=batch_id,
                         started_at=datetime.now(timezone.utc).isoformat())

    def write(self, state, **fields):
        if not self.root:
            return
        country, product, retailer, day = (
            self.data[key] for key in ("country", "product", "retailer", "source_date")
        )
        name = f"{country}-{product}-{retailer.casefold().replace(' ', '')}.attempts"
        target = Path(self.root) / day / name / f"{self.id}.json"
        temp = target.with_suffix(".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(dict(self.data, state=state, **fields)), encoding="utf-8")
            os.replace(temp, target)
        except OSError as exc:
            print(f"DX_DDAY_RECEIPT_WRITE_FAILED {country} {product} {retailer} {type(exc).__name__}", flush=True)

    def heartbeat(self):
        self.write("running", expires_at=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())

    def committed(self, source_date, batch_id, count, main_count, bsr_count):
        if not batch_id or type(count) is not int or count <= 0:
            return
        date.fromisoformat(str(source_date))
        self.stop_running()
        if self.data["source_date"] != str(source_date):
            self.write("unverified")
        self.data.update(source_date=str(source_date), batch_id=batch_id)
        self.write("committed", outcome="loaded", count=count, main_count=main_count,
                   bsr_count=bsr_count, completed_at=datetime.now(timezone.utc).isoformat())
        self.finished = True

    def committed_output(self, lines, *, expected_count=None):
        if not self.root:
            return
        marker = "[dx_receipt_commit] "
        for line in lines:
            if marker not in line:
                continue
            try:
                day, batch, count, main, bsr = json.loads(line.split(marker, 1)[1])
                day = date.fromisoformat(day)
            except (TypeError, ValueError):
                continue
            if (batch == self.data["batch_id"] and count and (expected_count is None or count == expected_count)
                    and all(type(n) is int and n >= 0 for n in (count, main, bsr))):
                self.committed(day, batch, count, main, bsr)
                return

    def stop_running(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join()


@contextmanager
def collection_attempt(country, product, retailer, source_date, batch_id=None, *, enabled=True):
    attempt = Attempt(country, product, retailer, source_date, batch_id)
    attempt.stop = threading.Event()
    attempt.thread = None
    attempt.finished = False
    if not enabled:
        attempt.root = None
    if attempt.root:
        attempt.data["batch_id"] = batch_id or attempt.id
        attempt.heartbeat()

        def renew():
            while not attempt.stop.wait(60):
                attempt.heartbeat()

        attempt.thread = threading.Thread(target=renew, daemon=True)
        attempt.thread.start()
    try:
        yield attempt
    finally:
        attempt.stop_running()
        if not attempt.finished:
            attempt.write("unverified")
