"""Durable, sandbox-only SPY 0DTE execution. One worker/process only."""
import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

from broker_check import account_summary, client_from_env

TERMINAL = ("CLOSED", "SKIPPED")
NY = ZoneInfo("America/New_York")
# Sandbox option data can be 15 minutes delayed without a real-time subscription; allow up to 20 minutes.
MAX_QUOTE_AGE_SECONDS = 20 * 60
# Exit when the option bid falls to 85% of its peak since fill (a 15% trailing stop).
TRAILING_STOP_KEEP = Decimal("0.85")


class BrokerError(RuntimeError):
    """Only constant, non-sensitive messages may be raised with this type."""


def response_data(response):
    if response.status_code != 200:
        raise BrokerError("BROKER_HTTP_ERROR")
    data = response.json()
    if isinstance(data, dict) and data.get("error_code"):
        raise BrokerError("BROKER_BUSINESS_ERROR")
    return data


def atm_contract(payload, now):
    timestamp = datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00"))
    if timestamp.astimezone(NY).date() != now.astimezone(NY).date():
        raise BrokerError("ENTRY_NOT_TODAY")
    direction = payload["direction"]
    if direction not in {"CALL", "PUT"}:
        raise BrokerError("INVALID_DIRECTION")
    strike = Decimal(str(payload["entry"])).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    expiry = now.astimezone(NY).date()
    symbol = f"SPY{expiry:%y%m%d}{direction[0]}{int(strike * 1000):08d}"
    return {"symbol": symbol, "strike": str(strike), "expiry": expiry.isoformat(),
            "direction": direction}


def order_payload(contract, client_id, side, limit=None, quantity=1):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 5:
        raise BrokerError("INVALID_QUANTITY")
    quantity_text = str(quantity)
    order = {"client_order_id": client_id, "combo_type": "NORMAL",
             "order_type": "LIMIT" if side == "BUY" else "MARKET", "quantity": quantity_text,
             "option_strategy": "SINGLE", "side": side, "time_in_force": "DAY",
             "entrust_type": "QTY", "instrument_type": "OPTION", "market": "US",
             "symbol": "SPY", "position_intent": "BUY_TO_OPEN" if side == "BUY" else "SELL_TO_CLOSE",
             "legs": [{"side": side, "quantity": quantity_text, "symbol": "SPY",
                       "strike_price": contract["strike"], "option_expire_date": contract["expiry"],
                       "instrument_type": "OPTION", "option_type": contract["direction"], "market": "US"}]}
    if side == "BUY":
        if limit is None or not Decimal(str(limit)).is_finite() or Decimal(str(limit)) <= 0:
            raise BrokerError("INVALID_LIMIT")
        order["limit_price"] = str(limit)
    return order


def checked_underlying(data):
    if not isinstance(data, list):
        raise BrokerError("UNEXPECTED_UNDERLYING_RESPONSE")
    matches = [item for item in data if isinstance(item, dict) and item.get("symbol") == "SPY"]
    if len(matches) != 1:
        raise BrokerError("UNDERLYING_UNAVAILABLE")
    price = Decimal(str(matches[0].get("price", "0")))
    if not price.is_finite() or price <= 0:
        raise BrokerError("UNDERLYING_UNAVAILABLE")
    return price


def checked_option_prices(data, contract, now):
    if not isinstance(data, list):
        raise BrokerError("UNEXPECTED_QUOTE_RESPONSE")
    matches = [item for item in data if isinstance(item, dict) and item.get("symbol") == contract["symbol"]]
    if len(matches) != 1:
        raise BrokerError("ATM_CONTRACT_UNAVAILABLE")
    item = matches[0]
    age = now.timestamp() - int(item["quote_time"]) / 1000
    ask, bid = Decimal(str(item["ask"])), Decimal(str(item["bid"]))
    # A zero bid is a real exit observation (no buyers left); entries still reject it in checked_quote.
    if not -5 <= age <= MAX_QUOTE_AGE_SECONDS or not ask.is_finite() or not bid.is_finite() or not 0 <= bid <= ask or ask <= 0:
        raise BrokerError(f"INVALID_OR_STALE_QUOTE age={age:.0f}s bid={bid} ask={ask}")
    if Decimal(str(item["strike_price"])) != Decimal(contract["strike"]):
        raise BrokerError("CONTRACT_MISMATCH")
    return bid, ask


def checked_quote(data, contract, now, premium_cap):
    bid, ask = checked_option_prices(data, contract, now)
    if bid == 0:
        raise BrokerError(f"INVALID_OR_STALE_QUOTE bid=0 ask={ask}")
    # Buy at the observed ask, rounded up to a cent; never use underlying levels as premiums.
    from decimal import ROUND_CEILING
    limit = ask.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    if premium_cap is not None and limit > premium_cap:
        raise BrokerError("PREMIUM_CAP_EXCEEDED")
    return str(limit)


def checked_order(data, client_id, side, quantity=1):
    if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
        raise BrokerError("UNEXPECTED_ORDER_RESPONSE")
    orders = [item for item in data["orders"] if item.get("client_order_id") == client_id]
    if len(orders) != 1:
        raise BrokerError("ORDER_NOT_FOUND")
    order = orders[0]
    status = order["status"]
    filled = Decimal(str(order.get("filled_quantity", "0")))
    expected = Decimal(quantity)
    if order.get("side") != side or Decimal(str(order["total_quantity"])) != expected:
        raise BrokerError("ORDER_MISMATCH")
    if status not in {"PENDING", "SUBMITTED", "CANCELLED", "FILLED", "FAILED", "PARTIAL_FILLED"}:
        raise BrokerError("UNKNOWN_ORDER_STATUS")
    if not filled.is_finite() or filled < 0 or filled > expected:
        raise BrokerError("UNEXPECTED_FILL_QUANTITY")
    if status == "FILLED" and filled != expected:
        raise BrokerError("INCONSISTENT_FILL")
    if status == "PARTIAL_FILLED" and not 0 < filled < expected:
        raise BrokerError("INCONSISTENT_PARTIAL_FILL")
    try:
        average = Decimal(str(order.get("filled_price") or "0"))
    except InvalidOperation:
        average = Decimal("0")
    # Zero or unreadable prices are returned as None so the caller can fall back to the entry limit.
    if filled == 0 or not average.is_finite() or average <= 0:
        average = None
    return status, int(filled), average


class SandboxBroker:
    def __init__(self, account_number, premium_cap, quantity=5):
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 5:
            raise BrokerError("INVALID_QUANTITY")
        self.trade = client_from_env()  # Rejects every host except api.sandbox.webull.com.
        sdk = self.trade.account_v2.client
        sdk.set_token_dir(os.environ.get("WEBULL_OPENAPI_TOKEN_DIR", ".local/webull-token"))
        from webull.data.data_client import DataClient
        self.data = DataClient(sdk)
        accounts = response_data(self.trade.account_v2.get_account_list())
        account_summary(accounts)
        matches = [a for a in accounts if a.get("account_number") == account_number
                   and a.get("account_type") == "CASH"]
        if len(matches) != 1:
            raise BrokerError("PAPER_ACCOUNT_NOT_FOUND")
        self.account_id = matches[0]["account_id"]
        self.premium_cap = premium_cap
        self.quantity = quantity

    def underlying_price(self):
        return checked_underlying(response_data(self.data.market_data.get_snapshot("SPY", "US_STOCK")))

    def prepare(self, payload, client_id, now):
        contract = atm_contract(payload, now)
        quote = response_data(self.data.option_market_data.get_option_snapshot(contract["symbol"], "US_OPTION"))
        contract["limit"] = checked_quote(quote, contract, now, self.premium_cap)
        preview = response_data(self.trade.order_v3.preview_order(
            self.account_id, [order_payload(contract, client_id, "BUY", contract["limit"], self.quantity)]))
        if not isinstance(preview, dict) or "estimated_cost" not in preview:
            raise BrokerError("UNCONFIRMED_PREVIEW")
        cost = Decimal(str(preview["estimated_cost"]))
        if not cost.is_finite() or cost <= 0:
            raise BrokerError("INVALID_PREVIEW_COST")
        return contract

    def place(self, contract, client_id, side, quantity=None):
        quantity = self.quantity if quantity is None else quantity
        data = response_data(self.trade.order_v3.place_order(
            self.account_id, [order_payload(contract, client_id, side, contract.get("limit"), quantity)]))
        if not isinstance(data, dict) or data.get("client_order_id") != client_id or not data.get("order_id"):
            raise BrokerError("UNCONFIRMED_SUBMISSION")

    def detail(self, client_id, side, quantity=None):
        quantity = self.quantity if quantity is None else quantity
        return checked_order(response_data(self.trade.order_v3.get_order_detail(self.account_id, client_id)),
                             client_id, side, quantity)

    def bid(self, contract, now):
        quote = response_data(self.data.option_market_data.get_option_snapshot(contract["symbol"], "US_OPTION"))
        return checked_option_prices(quote, contract, now)[0]

    def cancel(self, client_id):
        response_data(self.trade.order_v3.cancel_order(self.account_id, client_id))


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS paper_trades (
        trade_id TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL,
        contract TEXT, buy_id TEXT NOT NULL UNIQUE, sell_id TEXT NOT NULL UNIQUE,
        submitted_at TEXT, exit_requested INTEGER NOT NULL DEFAULT 0,
        last_error TEXT, updated_at TEXT NOT NULL,
        filled_quantity INTEGER NOT NULL DEFAULT 0)""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(paper_trades)")}
    if "filled_quantity" not in columns:
        db.execute("ALTER TABLE paper_trades ADD COLUMN filled_quantity INTEGER NOT NULL DEFAULT 0")
    for name in ("fill_price", "peak_price", "exit_reason"):
        if name not in columns:
            db.execute(f"ALTER TABLE paper_trades ADD COLUMN {name} TEXT")


def enqueue(db, trade_id, canonical, now):
    # Separate namespace prevents IDs previously generated by the dry-run recorder being used.
    buy_id = uuid.uuid5(uuid.NAMESPACE_URL, "paper-buy:" + trade_id).hex
    sell_id = uuid.uuid5(uuid.NAMESPACE_URL, "paper-sell:" + trade_id).hex
    db.execute("INSERT INTO paper_trades (trade_id,payload,state,buy_id,sell_id,updated_at) VALUES (?,?,?,?,?,?)",
               (trade_id, canonical, "PREPARE", buy_id, sell_id, now.isoformat()))


class PaperWorker:
    def __init__(self, settings, broker, clock=None):
        self.settings, self.broker = settings, broker
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.stop_event = threading.Event()
        self.thread = None
        self.last_tick = None

    def start(self):
        self.thread = threading.Thread(target=self.run, name="paper-worker", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=20)

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                # Never log SDK exception text or signed request/response bodies.
                pass
            self.stop_event.wait(5)

    def notify(self, trade_id, changes):
        topic = os.environ.get("NTFY_TOPIC", "").strip()
        state = changes.get("state")
        labels = {"BUY_PENDING": "ORDER SENT to Webull paper", "FILLED": "ORDER FILLED",
                  "CLOSED": "TRADE CLOSED", "SKIPPED": "SIGNAL SKIPPED", "BLOCKED": "NEEDS ATTENTION"}
        if not topic or state not in labels:
            return
        text = labels[state] + f" - {trade_id}" + (f" ({changes['last_error']})" if changes.get("last_error") else "")
        def send():
            try:
                import urllib.request
                urllib.request.urlopen(urllib.request.Request(
                    f"https://ntfy.sh/{topic}", data=text.encode(), headers={"Title": "SPY paper bot"}), timeout=5).close()
            except Exception:
                pass
        threading.Thread(target=send, daemon=True).start()

    def update(self, trade_id, **changes):
        self.notify(trade_id, changes)
        changes["updated_at"] = self.clock().isoformat()
        with sqlite3.connect(self.settings.database, timeout=2) as db:
            columns = ",".join(f"{name}=?" for name in changes)
            db.execute(f"UPDATE paper_trades SET {columns} WHERE trade_id=?", (*changes.values(), trade_id))

    def mark_filled(self, trade_id, row, filled, average):
        # If the fill price is missing, the entry limit (at or above the fill) stands in, which exits slightly early rather than late.
        baseline = str(average or Decimal(json.loads(row["contract"])["limit"]))
        self.update(trade_id, state="FILLED", filled_quantity=filled, fill_price=baseline,
                    peak_price=baseline, last_error=None)

    def check_trailing_stop(self, trade_id, row, now):
        # Uses the bid, the price a market sell receives. A stale or missing quote raises before any exit is decided.
        contract = json.loads(row["contract"])
        bid = self.broker.bid(contract, now)
        previous = Decimal(row["peak_price"] or contract["limit"])
        peak = max(previous, bid)
        changes = {"last_error": None}
        if peak != previous:
            changes["peak_price"] = str(peak)
        if bid <= peak * TRAILING_STOP_KEEP:
            changes.update(exit_requested=1, exit_reason="TRAILING_STOP")
        self.update(trade_id, **changes)

    def tick(self):
        now = self.clock()
        self.last_tick = now
        with sqlite3.connect(self.settings.database, timeout=2) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM paper_trades WHERE state NOT IN ('CLOSED','SKIPPED') ORDER BY rowid LIMIT 1").fetchone()
        if not row:
            return
        row = dict(row)
        trade_id, state = row["trade_id"], row["state"]
        local = now.astimezone(NY)
        # Server-side cutoff remains effective if an exit webhook is lost.
        cutoff = (local.hour * 100 + local.minute >= 1559
                  or datetime.fromisoformat(json.loads(row["payload"])["timestamp"].replace("Z", "+00:00")).astimezone(NY).date() < local.date())
        paused = Path(self.settings.kill_file).exists()
        want_exit = bool(row["exit_requested"] or cutoff or paused)
        try:
            if state == "PREPARE":
                payload = json.loads(row["payload"])
                timestamp = datetime.fromisoformat(payload["timestamp"].replace("Z", "+00:00"))
                if want_exit or not 0 <= (now - timestamp).total_seconds() <= 90:
                    self.update(trade_id, state="SKIPPED", last_error="ENTRY_EXPIRED_OR_PAUSED")
                    return
                contract = self.broker.prepare(payload, row["buy_id"], now)
                self.update(trade_id, state="PREPARED", contract=json.dumps(contract), last_error=None)
            elif state == "PREPARED":
                # Recheck exit intent after preparation, before persisting a submission intent.
                signal_time = datetime.fromisoformat(json.loads(row["payload"])["timestamp"].replace("Z", "+00:00"))
                if want_exit or (now - signal_time).total_seconds() > 90 or (now - datetime.fromisoformat(row["updated_at"])).total_seconds() > 15:
                    self.update(trade_id, state="SKIPPED", last_error="ENTRY_EXPIRED_OR_PAUSED")
                    return
                with sqlite3.connect(self.settings.database, timeout=2) as db:
                    db.execute("BEGIN IMMEDIATE")
                    claimed = db.execute("UPDATE paper_trades SET state='BUY_SUBMITTING',submitted_at=?,updated_at=? WHERE trade_id=? AND state='PREPARED' AND exit_requested=0",
                                         (now.isoformat(), now.isoformat(), trade_id)).rowcount
                if not claimed:
                    return
                self.broker.place(json.loads(row["contract"]), row["buy_id"], "BUY")
                self.update(trade_id, state="BUY_PENDING", last_error=None)
            elif state in {"BUY_SUBMITTING", "BUY_PENDING", "BUY_CANCELLING"}:
                # A timed-out or interrupted submission is looked up, NEVER submitted again.
                quantity = self.settings.paper_quantity
                status, filled, average = self.broker.detail(row["buy_id"], "BUY", quantity)
                if status == "FILLED" and filled == quantity:
                    self.mark_filled(trade_id, row, filled, average)
                elif status in {"CANCELLED", "FAILED"}:
                    if filled:
                        self.mark_filled(trade_id, row, filled, average)
                    else:
                        self.update(trade_id, state="CLOSED", filled_quantity=filled, last_error=None)
                elif want_exit or state == "BUY_CANCELLING" or (now - datetime.fromisoformat(row["submitted_at"])).total_seconds() >= 60:
                    self.update(trade_id, state="BUY_CANCELLING", filled_quantity=filled)
                    self.broker.cancel(row["buy_id"])
            elif state == "FILLED" and want_exit:
                self.update(trade_id, state="SELL_SUBMITTING")
                self.broker.place(json.loads(row["contract"]), row["sell_id"], "SELL",
                                  int(row["filled_quantity"]))
                self.update(trade_id, state="SELL_PENDING", last_error=None)
            elif state == "FILLED":
                self.check_trailing_stop(trade_id, row, now)
            elif state in {"SELL_SUBMITTING", "SELL_PENDING"}:
                quantity = int(row["filled_quantity"])
                status, filled, _ = self.broker.detail(row["sell_id"], "SELL", quantity)
                if status == "FILLED" and filled == quantity:
                    self.update(trade_id, state="CLOSED", last_error=None)
                elif status in {"CANCELLED", "FAILED"}:
                    self.update(trade_id, state="BLOCKED", last_error="EXIT_REQUIRES_RECONCILIATION")
        except Exception as error:
            safe_error = str(error) if isinstance(error, BrokerError) else "BROKER_CHECK_FAILED"
            if state == "PREPARE":
                self.update(trade_id, state="SKIPPED", last_error=safe_error)
            else:
                self.update(trade_id, last_error=safe_error)
