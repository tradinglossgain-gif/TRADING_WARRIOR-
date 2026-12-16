import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app import Settings, create_app
from paper import (BrokerError, PaperWorker, atm_contract, checked_order,
                   checked_quote, checked_underlying, enqueue, order_payload)


class FakeBroker:
    def __init__(self):
        self.placements = []
        self.cancellations = []
        self.status = ("PENDING", 0)
        self.fail_after_place = False

    def prepare(self, payload, client_id, now):
        return {**atm_contract(payload, now), "limit": "1.36"}

    def place(self, contract, client_id, side, quantity=1):
        self.placements.append((contract, client_id, side, quantity))
        if self.fail_after_place:
            raise TimeoutError("secret SDK exception must not be stored")

    def detail(self, client_id, side, quantity=1):
        return self.status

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
    five_lot = order_payload(c, "id-5", "BUY", "1.36", quantity=5)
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
                            "filled_quantity": "2", "status": "PARTIAL_FILLED"}]}
    assert checked_order(partial, "five", "BUY", quantity=5) == ("PARTIAL_FILLED", 2)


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


def test_paper_intake_atomically_queues_and_blocks_next_entry_until_close(tmp_path, monkeypatch):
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
        assert client.post("/webhook", json={**payload, "action": "EXIT_SL"}).status_code == 200
        now[0] += timedelta(seconds=61)
        assert client.post("/webhook", json={**payload, "trade_id": "trade-2", "timestamp": now[0].isoformat()}).status_code == 409
        client.app.state.paper_worker.tick()
        assert not fake.placements
        assert client.get("/health").json()["paper_states"] == {"SKIPPED": 1}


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
