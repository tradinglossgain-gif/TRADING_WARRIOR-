import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app import Settings, create_app
from paper import (BrokerError, PaperWorker, atm_contract, checked_option_prices,
                   checked_order, checked_quote, checked_underlying, enqueue,
                   initialize, order_payload)


class FakeBroker:
    def __init__(self):
        self.placements = []
        self.cancellations = []
        self.status = ("PENDING", 0)
        self.average = None
        self.bid_value = Decimal("1.00")
        self.bid_error = None
        self.fail_after_place = False

    def prepare(self, payload, client_id, now):
        return {**atm_contract(payload, now), "limit": "1.36"}

    def place(self, contract, client_id, side, quantity=1):
        self.placements.append((contract, client_id, side, quantity))
        if self.fail_after_place:
            raise TimeoutError("secret SDK exception must not be stored")

    def detail(self, client_id, side, quantity=1):
        return (*self.status, self.average)

    def bid(self, contract, now):
        if self.bid_error:
            raise self.bid_error
        return self.bid_value

    def cancel(self, client_id):
        self.cancellations.append(client_id)


@pytest.fixture
def worker(tmp_path):
    now = [datetime(2026, 10, 12, 14, 0, tzinfo=timezone.utc)]
    settings = Settings("x" * 40, str(tmp_path / "db.sqlite3"), str(tmp_path / "PAUSED"))
    create_app(settings, lambda: now[0])
    payload = {"trade_id": "SPY-5-test", "timestamp": now[0].isoformat(), "symbol": "SPY",
               "direction": "CALL", "entry": 778.62, "stop": 777, "target": 782}
    with sqlite3.connect(settings.database) as db:
        enqueue(db, payload["trade_id"], json.dumps(payload), now[0])
    fake = FakeBroker()
    return PaperWorker(settings, fake, lambda: now[0]), fake, now, payload


def row(worker):
    with sqlite3.connect(worker.settings.database) as db:
        db.row_factory = sqlite3.Row
        return dict(db.execute("SELECT * FROM paper_trades").fetchone())


def test_atm_0dte_and_close_intent(worker):
    w, fake, now, payload = worker
    c = atm_contract(payload, now[0])
    assert c["strike"] == "779" and c["expiry"] == "2026-10-12"
    assert c["symbol"] == "SPY261012C00779000"
    order = order_payload(c, "id", "SELL")
    assert order["position_intent"] == "SELL_TO_CLOSE" and order["quantity"] == "1"
    assert "limit_price" not in order
    five_lot = order_payload(c, "id-5", "BUY", quantity=5)
    assert five_lot["order_type"] == "MARKET" and "limit_price" not in five_lot
    assert five_lot["quantity"] == five_lot["legs"][0]["quantity"] == "5"
    with pytest.raises(BrokerError):
        atm_contract(payload, now[0] + timedelta(days=1))


def test_paper_quantity_configuration_is_bounded(monkeypatch):
    monkeypatch.setenv("WEBHOOK_TOKEN", "x" * 40)
    monkeypatch.delenv("WEBHOOK_TOKEN_FILE", raising=False)
    monkeypatch.setenv("PAPER_QUANTITY", "5")
    assert Settings.from_env().paper_quantity == 5
    monkeypatch.setenv("PAPER_QUANTITY", "6")
    with pytest.raises(RuntimeError, match="PAPER_QUANTITY"):
        Settings.from_env()


def test_duplicate_worker_ticks_never_duplicate_buy_and_exit_uses_same_contract(worker):
    w, fake, now, payload = worker
    w.tick()  # prepare
    w.tick()  # submit once
    for _ in range(3):
        w.tick()
    assert len(fake.placements) == 1 and row(w)["state"] == "BUY_PENDING"
    fake.status = ("FILLED", 5)
    w.tick()
    w.update(payload["trade_id"], exit_requested=1)
    w.tick()
    assert len(fake.placements) == 2
    assert fake.placements[0][0] == fake.placements[1][0]
    assert fake.placements[1][2] == "SELL"
    w.tick()
    assert row(w)["state"] == "CLOSED"
    w.tick()
    assert len(fake.placements) == 2


def test_timeout_and_restart_look_up_instead_of_resubmitting(worker):
    w, fake, now, payload = worker
    fake.fail_after_place = True
    w.tick()
    w.tick()
    assert row(w)["state"] == "BUY_SUBMITTING"
    assert "secret" not in row(w)["last_error"]
    restarted = PaperWorker(w.settings, fake, lambda: now[0])
    restarted.tick()
    assert len(fake.placements) == 1


def test_exit_before_submission_and_stale_entry_are_skipped(worker):
    w, fake, now, payload = worker
    w.tick()
    w.update(payload["trade_id"], exit_requested=1)
    w.tick()
    assert row(w)["state"] == "SKIPPED" and not fake.placements


def test_unfilled_order_is_cancelled_then_fill_race_is_reconciled(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    now[0] += timedelta(seconds=61)
    w.tick()
    assert fake.cancellations and row(w)["state"] == "BUY_CANCELLING"
    w.update(payload["trade_id"], exit_requested=1)
    fake.status = ("FILLED", 5)
    w.tick()
    w.tick()
    assert len(fake.placements) == 2 and fake.placements[-1][2] == "SELL"


def test_server_cutoff_closes_filled_trade_without_exit_alert(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    fake.status = ("FILLED", 5)
    w.tick()
    now[0] = now[0].replace(hour=19, minute=59)  # 15:59 New York
    w.tick()
    assert fake.placements[-1][2] == "SELL"


def test_partial_entry_is_cancelled_and_only_filled_quantity_is_closed(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    fake.status = ("PARTIAL_FILLED", 2)
    now[0] += timedelta(seconds=61)
    w.tick()
    assert fake.cancellations and row(w)["state"] == "BUY_CANCELLING"
    fake.status = ("CANCELLED", 2)
    w.tick()
    assert row(w)["state"] == "FILLED" and row(w)["filled_quantity"] == 2
    w.update(payload["trade_id"], exit_requested=1)
    w.tick()
    assert fake.placements[-1][2:] == ("SELL", 2)
    fake.status = ("FILLED", 2)
    w.tick()
    assert row(w)["state"] == "CLOSED"


def test_trailing_stop_exits_when_bid_falls_fifteen_percent_from_fill(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    fake.status, fake.average = ("FILLED", 5), Decimal("1.00")
    w.tick()
    assert row(w)["fill_price"] == row(w)["peak_price"] == "1.00"
    fake.bid_value = Decimal("0.86")
    w.tick()
    assert row(w)["state"] == "FILLED" and row(w)["exit_requested"] == 0
    fake.bid_value = Decimal("0.85")
    w.tick()
    assert row(w)["exit_requested"] == 1 and row(w)["exit_reason"] == "TRAILING_STOP"
    w.tick()
    assert fake.placements[-1][2:] == ("SELL", 5)


def test_trailing_stop_follows_peak_bid_and_never_loosens(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    fake.status, fake.average = ("FILLED", 5), Decimal("1.00")
    w.tick()
    for bid, peak in (("1.20", "1.20"), ("1.05", "1.20")):
        fake.bid_value = Decimal(bid)
        w.tick()
        assert row(w)["peak_price"] == peak and row(w)["exit_requested"] == 0
    fake.bid_value = Decimal("1.02")  # 85% of the 1.20 peak
    w.tick()
    assert row(w)["exit_requested"] == 1


def test_trailing_stop_waits_for_a_valid_quote_before_exiting(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    fake.status, fake.average = ("FILLED", 5), Decimal("1.00")
    w.tick()
    fake.bid_error = BrokerError("INVALID_OR_STALE_QUOTE age=1500s")
    w.tick()
    assert row(w)["state"] == "FILLED" and row(w)["exit_requested"] == 0
    assert row(w)["last_error"] == "INVALID_OR_STALE_QUOTE age=1500s"


def test_missing_average_fill_price_uses_entry_limit_as_trailing_baseline(worker):
    w, fake, now, payload = worker
    w.tick()
    w.tick()
    fake.status = ("FILLED", 5)
    w.tick()
    assert row(w)["fill_price"] == row(w)["peak_price"] == "1.36"


def test_existing_paper_table_gains_trailing_columns(tmp_path):
    with sqlite3.connect(tmp_path / "old.sqlite3") as db:
        db.execute("""CREATE TABLE paper_trades (trade_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
            state TEXT NOT NULL, contract TEXT, buy_id TEXT NOT NULL UNIQUE, sell_id TEXT NOT NULL UNIQUE,
            submitted_at TEXT, exit_requested INTEGER NOT NULL DEFAULT 0, last_error TEXT,
            updated_at TEXT NOT NULL, filled_quantity INTEGER NOT NULL DEFAULT 0)""")
        initialize(db)
        columns = {info[1] for info in db.execute("PRAGMA table_info(paper_trades)")}
    assert {"fill_price", "peak_price", "exit_reason"} <= columns


def test_invalid_quotes_and_fill_business_status_fail_closed(worker):
    w, fake, now, payload = worker
    c = atm_contract(payload, now[0])
    quote = {"symbol": c["symbol"], "quote_time": int(now[0].timestamp()*1000),
             "strike_price": "779", "bid": "1.35", "ask": "1.36"}
    assert checked_quote([quote], c, now[0], Decimal("3")) == "1.36"
    for changes in ({"quote_time": 1}, {"ask": "3.01"}, {"bid": "2"}, {"symbol": "wrong"}):
        with pytest.raises(BrokerError):
            checked_quote([{**quote, **changes}], c, now[0], Decimal("3"))
    for data in ({"error_code": "DENIED"}, {"orders": []},
                 {"orders": [{"client_order_id": "id", "side": "BUY", "total_quantity": "1",
                               "filled_quantity": "0", "status": "FILLED"}]}):
        with pytest.raises(BrokerError):
            checked_order(data, "id", "BUY")
    partial = {"orders": [{"client_order_id": "five", "side": "BUY", "total_quantity": "5",
                            "filled_quantity": "2", "status": "PARTIAL_FILLED", "filled_price": "0.98"}]}
    assert checked_order(partial, "five", "BUY", quantity=5) == ("PARTIAL_FILLED", 2, Decimal("0.98"))


def test_zero_bid_is_a_valid_exit_price_but_not_a_valid_entry_quote(worker):
    w, fake, now, payload = worker
    c = atm_contract(payload, now[0])
    quote = {"symbol": c["symbol"], "strike_price": "779", "bid": "0", "ask": "0.05",
             "quote_time": int(now[0].timestamp() * 1000)}
    assert checked_option_prices([quote], c, now[0]) == (Decimal("0"), Decimal("0.05"))
    with pytest.raises(BrokerError, match="INVALID_OR_STALE_QUOTE"):
        checked_quote([quote], c, now[0], Decimal("3"))


def test_option_quote_age_allows_sandbox_delay_up_to_twenty_minutes(worker):
    w, fake, now, payload = worker
    c = atm_contract(payload, now[0])
    quote = {"symbol": c["symbol"], "strike_price": "779", "bid": "1.35", "ask": "1.36",
             "quote_time": int((now[0] - timedelta(minutes=19)).timestamp() * 1000)}
    assert checked_quote([quote], c, now[0], Decimal("3")) == "1.36"
    too_old = {**quote, "quote_time": int((now[0] - timedelta(minutes=20, seconds=1)).timestamp() * 1000)}
    with pytest.raises(BrokerError, match="INVALID_OR_STALE_QUOTE"):
        checked_quote([too_old], c, now[0], Decimal("3"))


def test_selftest_underlying_price_must_be_one_finite_spy_row():
    now = datetime(2026, 10, 12, 14, 0, tzinfo=timezone.utc)
    price = checked_underlying([{"symbol": "SPY", "price": "694.23"}, {"symbol": "QQQ", "price": "600"}])
    assert price == Decimal("694.23")
    assert atm_contract({"timestamp": now.isoformat(), "direction": "PUT", "entry": price}, now)["symbol"] \
        == "SPY261012P00694000"
    for data in ({"symbol": "SPY", "price": "694"}, [{"symbol": "QQQ", "price": "600"}],
                 [{"symbol": "SPY", "price": "694"}, {"symbol": "SPY", "price": "695"}],
                 [{"symbol": "SPY", "price": "0"}], [{"symbol": "SPY", "price": "NaN"}]):
        with pytest.raises(BrokerError):
            checked_underlying(data)


def test_dry_run_records_are_not_replayed_into_paper_orders(worker):
    w, fake, now, payload = worker
    with sqlite3.connect(w.settings.database) as db:
        db.execute("DELETE FROM paper_trades")
        db.execute("INSERT INTO events VALUES ('historical','hash','{}',?,'old-id')", (now[0].isoformat(),))
    w.tick()
    assert not fake.placements


def test_paper_intake_blocks_second_entry_until_first_exit_is_requested(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    monkeypatch.setattr(PaperWorker, "start", lambda self: setattr(self, "thread", SimpleNamespace(
        is_alive=lambda: True, join=lambda timeout: None)))
    now = [datetime(2026, 10, 12, 14, 0, tzinfo=timezone.utc)]
    settings = Settings("x" * 40, str(tmp_path / "db"), str(tmp_path / "PAUSED"), paper_enabled=True)
    fake = FakeBroker()
    payload = {"token": settings.token, "trade_id": "trade-1", "timestamp": now[0].isoformat(),
               "symbol": "SPY", "direction": "CALL", "entry": 778.62, "stop": 777, "target": 782}
    with TestClient(create_app(settings, lambda: now[0], fake)) as client:
        assert client.post("/webhook", json=payload).json()["status"] == "queued"
        assert client.post("/webhook", json=payload).json()["status"] == "duplicate"
        with sqlite3.connect(settings.database) as db:
            assert db.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0] == 1
        now[0] += timedelta(seconds=61)
        assert client.post("/webhook", json={**payload, "trade_id": "trade-2", "timestamp": now[0].isoformat()}).status_code == 409
        assert client.post("/webhook", json={**payload, "action": "EXIT_SL"}).status_code == 200
        client.app.state.paper_worker.tick()
        assert not fake.placements
        assert client.get("/health").json()["paper_states"] == {"SKIPPED": 1}


@pytest.fixture
def paper_client(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    monkeypatch.setattr(PaperWorker, "start", lambda self: setattr(self, "thread", SimpleNamespace(
        is_alive=lambda: True, join=lambda timeout: None)))
    now = [datetime(2026, 10, 12, 14, 0, tzinfo=timezone.utc)]
    settings = Settings("x" * 40, str(tmp_path / "db"), str(tmp_path / "PAUSED"), paper_enabled=True)
    fake = FakeBroker()
    payload = {"token": settings.token, "trade_id": "trade-1", "timestamp": now[0].isoformat(),
               "symbol": "SPY", "direction": "CALL", "entry": 778.62, "stop": 777, "target": 782}
    with TestClient(create_app(settings, lambda: now[0], fake)) as client:
        yield client, fake, now, payload


def queue_reversal_behind_fill(client, fake, now, payload):
    worker = client.app.state.paper_worker
    assert client.post("/webhook", json=payload).json()["status"] == "queued"
    worker.tick()  # prepare
    worker.tick()  # submit buy
    fake.status = ("FILLED", 5)
    worker.tick()  # record fill
    now[0] += timedelta(seconds=61)
    exit_alert = {**payload, "action": "EXPIRE", "timestamp": now[0].isoformat()}
    assert client.post("/webhook", json=exit_alert).status_code == 200
    reversal = {**payload, "trade_id": "trade-2", "direction": "PUT", "stop": 780, "target": 776,
                "timestamp": now[0].isoformat()}
    assert client.post("/webhook", json=reversal).json()["status"] == "queued"


def test_reversal_entry_waits_for_exiting_trade_and_is_placed_after_it_closes(paper_client):
    client, fake, now, payload = paper_client
    queue_reversal_behind_fill(client, fake, now, payload)
    worker = client.app.state.paper_worker
    worker.tick()  # trade-1 SELL submitted
    assert [p[2] for p in fake.placements] == ["BUY", "SELL"]
    worker.tick()  # trade-1 CLOSED
    worker.tick()  # trade-2 PREPARE, not bought yet
    assert [p[2] for p in fake.placements] == ["BUY", "SELL"]
    worker.tick()  # trade-2 BUY submitted
    assert [p[2] for p in fake.placements] == ["BUY", "SELL", "BUY"]
    assert fake.placements[-1][0]["symbol"] == "SPY261012P00779000"


def test_reversal_entry_is_skipped_when_exit_outlasts_signal_window(paper_client):
    client, fake, now, payload = paper_client
    queue_reversal_behind_fill(client, fake, now, payload)
    now[0] += timedelta(seconds=91)
    worker = client.app.state.paper_worker
    worker.tick()  # trade-1 SELL submitted
    worker.tick()  # trade-1 CLOSED
    worker.tick()  # trade-2 expired before it could be prepared
    assert client.get("/health").json()["paper_states"] == {"CLOSED": 1, "SKIPPED": 1}
    assert [p[2] for p in fake.placements] == ["BUY", "SELL"]


def test_skipped_paper_entry_without_exit_does_not_block_next_entry(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    monkeypatch.setattr(PaperWorker, "start", lambda self: setattr(self, "thread", SimpleNamespace(
        is_alive=lambda: True, join=lambda timeout: None)))
    now = [datetime(2026, 10, 12, 14, 0, tzinfo=timezone.utc)]
    settings = Settings("x" * 40, str(tmp_path / "db"), str(tmp_path / "PAUSED"), paper_enabled=True)
    payload = {"token": settings.token, "trade_id": "trade-1", "timestamp": now[0].isoformat(),
               "symbol": "SPY", "direction": "CALL", "entry": 778.62, "stop": 777, "target": 782}
    with TestClient(create_app(settings, lambda: now[0], FakeBroker())) as client:
        assert client.post("/webhook", json=payload).json()["status"] == "queued"
        now[0] += timedelta(seconds=91)
        client.app.state.paper_worker.tick()
        assert client.get("/health").json()["paper_states"] == {"SKIPPED": 1}
        now[0] += timedelta(seconds=61)
        second = {**payload, "trade_id": "trade-2", "timestamp": now[0].isoformat()}
        response = client.post("/webhook", json=second)
        assert response.status_code == 200, response.json()
        assert response.json()["status"] == "queued"


def test_dry_run_entry_waits_for_matching_exit_before_next_entry(tmp_path):
    from fastapi.testclient import TestClient
    now = [datetime(2026, 10, 12, 14, 0, tzinfo=timezone.utc)]
    settings = Settings("x" * 40, str(tmp_path / "db"), str(tmp_path / "PAUSED"))
    payload = {"token": settings.token, "trade_id": "trade-1", "timestamp": now[0].isoformat(),
               "symbol": "SPY", "direction": "CALL", "entry": 778.62, "stop": 777, "target": 782}
    with TestClient(create_app(settings, lambda: now[0])) as client:
        assert client.post("/webhook", json=payload).json()["status"] == "recorded"
        now[0] += timedelta(seconds=61)
        second = {**payload, "trade_id": "trade-2", "timestamp": now[0].isoformat()}
        assert client.post("/webhook", json=second).status_code == 409
        assert client.post("/webhook", json={**payload, "action": "EXIT_SL"}).status_code == 200
        assert client.post("/webhook", json=second).json()["status"] == "recorded"


def test_preflight_requires_authentication_and_never_places_or_queues(worker):
    from fastapi.testclient import TestClient
    w, fake, now, payload = worker
    with TestClient(create_app(w.settings, lambda: now[0], fake)) as client:
        assert client.post("/paper/preflight?price=778.62").status_code == 401
        result = client.post("/paper/preflight?price=778.62", headers={"X-Webhook-Token": w.settings.token})
        assert result.json()["status"] == "preview_confirmed"
        assert result.json()["quantity"] == w.settings.paper_quantity
        assert not fake.placements
        with sqlite3.connect(w.settings.database) as db:
            assert db.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0] == 1
