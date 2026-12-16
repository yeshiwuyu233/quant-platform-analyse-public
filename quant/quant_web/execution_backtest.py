"""Daily execution simulation. Historical data is supplied independently of the signals."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from datetime import datetime


D = Decimal
ZERO = D(0)
ONE = D(1)
CENT = D("0.01")
BPS = D(10000)


class BacktestDataError(ValueError):
    """The input cannot support a reliable execution replay."""


def money(amount):
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def date_key(value):
    if len(value) != 8 or not value.isascii() or not value.isdigit():
        raise BacktestDataError(f"日期须为 YYYYMMDD: {value}")
    datetime.strptime(value, "%Y%m%d")
    return value


def number(value, *, allow_zero=False):
    try:
        parsed = D(str(value))
    except ArithmeticError as exc:
        raise BacktestDataError(f"无效数值: {value!r}") from exc
    if not parsed.is_finite() or parsed < 0 or (not allow_zero and not parsed):
        raise BacktestDataError(f"无效数值: {value!r}")
    return parsed


def quantity(value):
    result = number(value, allow_zero=True)
    if result != int(result):
        raise BacktestDataError(f"数量须为整数: {value!r}")
    return int(result)


@dataclass(frozen=True)
class Quote:
    open: Decimal
    close: Decimal
    reference: Decimal
    upper: Decimal | None
    lower: Decimal | None
    open_volume: int | None
    close_volume: int | None
    volume: int
    status: str
    limits_known: bool = True

    def __post_init__(self):
        if self.status not in {"trading", "suspended"}:
            raise BacktestDataError(f"未知交易状态: {self.status}")
        if self.status == "trading" and not all(
            value.is_finite() and value > 0 for value in (self.open, self.close, self.reference)
        ):
            raise BacktestDataError("交易日价格须为正数")
        if (self.upper is None) != (self.lower is None) or (
            self.upper is not None and not ZERO < self.lower <= self.upper
        ):
            raise BacktestDataError("涨跌停上下限不完整或无效")
        if self.status == "trading" and self.upper is not None and not (
            self.lower <= self.open <= self.upper and self.lower <= self.close <= self.upper
        ):
            raise BacktestDataError("行情价格超出涨跌停上下限")


@dataclass(frozen=True)
class CorporateAction:
    code: str
    record_date: str
    ex_date: str
    pay_date: str
    list_date: str
    shares_per_share: Decimal
    cash_per_share: Decimal


@dataclass(frozen=True)
class ExecutionModel:
    participation: Decimal
    slippage_bps: Decimal
    liquidity: str = "auction"

    def __post_init__(self):
        if not ZERO < self.participation <= ONE or not ZERO <= self.slippage_bps < BPS:
            raise BacktestDataError("成交参与率须在 (0,1]，滑点基点须在 [0,10000)")
        if self.liquidity not in {"auction", "prior_daily_proxy"}:
            raise BacktestDataError("未知成交量口径")


@dataclass(frozen=True)
class StockCosts:
    commission_bps: Decimal
    minimum_commission: Decimal
    transfer_bps: Decimal
    sell_stamp_bps: Decimal
    dividend_tax: Decimal

    def __post_init__(self):
        for value in asdict(self).values():
            number(value, allow_zero=True)
        if self.dividend_tax > ONE:
            raise BacktestDataError("股息税率须在 [0,1]")

    def fee(self, value, buy):
        commission = max(self.minimum_commission, value * self.commission_bps / BPS)
        tax = ZERO if buy else value * self.sell_stamp_bps / BPS
        return money(commission) + money(value * self.transfer_bps / BPS) + money(tax)


@dataclass
class StockLot:
    code: str
    signal_date: str
    entry_date: str
    exit_date: str | None
    shares: int
    pending_shares: int = 0


@dataclass(frozen=True)
class FuturesTerms:
    multiplier: Decimal
    tick: Decimal
    margin: Decimal
    open_bps: Decimal
    close_today_bps: Decimal
    close_bps: Decimal
    delivery_bps: Decimal

    def __post_init__(self):
        number(self.multiplier)
        number(self.tick)
        if not ZERO < self.margin <= ONE:
            raise BacktestDataError("保证金率须在 (0,1]")
        for rate in (self.open_bps, self.close_today_bps, self.close_bps, self.delivery_bps):
            number(rate, allow_zero=True)


@dataclass
class FuturesPosition:
    contract: str
    contracts: int
    basis: Decimal
    entry_date: str
    exit_date: str | None
    signal_date: str


class Ledger:
    def __init__(self, model):
        self.model = model
        self.orders = []
        self.events = []
        self.nav = []
        self.used = Counter()
        self.gaps = set()
        self.fees = ZERO
        self.slippage = ZERO
        self.peak = None
        self.max_drawdown = ZERO

    def capacity(self, date, code, side, phase, quote, previous, tick):
        if quote is None:
            self.gaps.add((date, code, "missing_quote"))
            return None, 0, "missing_quote"
        if quote.status == "suspended":
            return None, 0, "suspended"
        if not quote.limits_known:
            self.gaps.add((date, code, "unknown_price_limits"))
            return None, 0, "unknown_price_limits"
        reference = getattr(quote, phase)
        if side > 0 and quote.upper is not None and reference >= quote.upper:
            return None, 0, "limit_up"
        if side < 0 and quote.lower is not None and reference <= quote.lower:
            return None, 0, "limit_down"
        auction_volume = getattr(quote, phase + "_volume")
        key = (date, code, phase)
        if self.model.liquidity == "prior_daily_proxy":
            auction_volume = previous.volume if previous else None
            # Both simulated auctions share the cap based on the prior session.
            key = (date, code, "daily")
        if auction_volume is None:
            self.gaps.add((date, code, "missing_liquidity"))
            return None, 0, "missing_liquidity"
        available = max(0, int(auction_volume * self.model.participation) - self.used[key])
        if not available:
            return None, 0, "liquidity_cap"
        direction = ROUND_CEILING if side > 0 else ROUND_FLOOR
        slipped = reference * (ONE + side * self.model.slippage_bps / BPS)
        price = (slipped / tick).to_integral_value(rounding=direction) * tick
        if quote.upper is not None:
            price = min(quote.upper, max(quote.lower, price))
        if price <= ZERO:
            return None, 0, "invalid_fill_price"
        return price, available, None

    def order(self, date, code, signal_date, phase, side, requested, filled=0, *,
              price=None, reference=None, fee=ZERO, units=ONE, reason=None, impact=None):
        if filled:
            key = (date, code, phase if self.model.liquidity == "auction" else "daily")
            self.used[key] += filled
            self.fees += fee
            self.slippage += impact if impact is not None else money(abs(price - reference) * filled * units)
        self.orders.append(dict(date=date, code=code, signal_date=signal_date, phase=phase,
                                side="buy" if side > 0 else "sell", requested=requested,
                                filled=filled, reference=reference, price=price, fee=fee,
                                reason=reason))
        if impact is not None:
            self.orders[-1]["slippage_cost"] = impact

    def mark(self, date, cash, equity, **balances):
        drawdown = None
        if equity is not None:
            self.peak = max(self.peak, equity)
            drawdown = equity / self.peak - ONE if self.peak > ZERO else ZERO
            self.max_drawdown = min(self.max_drawdown, drawdown)
        self.nav.append(dict(date=date, cash=money(cash), equity=money(equity) if equity is not None else None,
                             drawdown=drawdown, **balances))

    def result(self, initial, **extra):
        end = self.nav[-1]["equity"] if self.nav else None
        missing = sorted(self.gaps)
        # Exact ending equity can be available even if a historical execution is uncertain.
        complete = end is not None and not missing
        reasons = Counter(order["reason"] for order in self.orders if order["reason"])
        thresholds = [order["equity_for_one_contract"] for order in self.orders
                      if "equity_for_one_contract" in order]
        return dict(
            initial=initial, ending_equity=end, complete=complete,
            net_profit=end - initial if complete else None,
            profit_before_costs=end - initial + self.fees + self.slippage if complete else None,
            net_return=end / initial - ONE if complete else None,
            max_drawdown=self.max_drawdown if complete else None,
            fees=self.fees, slippage=self.slippage, gaps=missing,
            execution_stats=dict(orders=len(self.orders), filled_orders=sum(bool(order["filled"]) for order in self.orders),
                                 reasons=dict(reasons), minimum_equity_for_one_contract=min(thresholds, default=None),
                                 maximum_equity_for_one_contract=max(thresholds, default=None)),
            orders=self.orders, events=self.events, daily=self.nav, **extra,
        )


def check_actions(actions, sessions):
    known_sessions = set(sessions)
    seen = set()
    for event in actions:
        key = (event.code, event.ex_date)
        if key in seen:
            raise BacktestDataError(f"同一股票同日公司行为须合并核验: {key}")
        seen.add(key)
        dates = (event.record_date, event.ex_date, event.pay_date, event.list_date)
        for day in dates:
            date_key(day)
            if sessions[0] <= day <= sessions[-1] and day not in known_sessions:
                raise BacktestDataError(f"公司行为日期不在交易日历: {event.code} {day}")
        if not event.record_date < event.ex_date <= min(event.pay_date, event.list_date):
            raise BacktestDataError(f"公司行为日期次序错误: {event.code} {dates}")
        number(event.shares_per_share, allow_zero=True)
        number(event.cash_per_share, allow_zero=True)


def _size_for_cash(requested, cash, price, costs, floor, step):
    upper = (min(requested, int(cash / price)) - floor) // step
    lower = 0
    filled = 0
    while lower <= upper:
        block = (lower + upper) // 2
        units = floor + block * step
        amount = money(price * units)
        if amount + costs.fee(amount, True) <= cash:
            filled = units
            lower = block + 1
        else:
            upper = block - 1
    return filled


def _buy_lot(code):
    # STAR Market purchases have a 200-share minimum and single-share increments.
    if code.startswith(("688", "689")) and code.endswith(".SH"):
        return 200, 1
    return (100, 1) if code.endswith(".BJ") else (100, 100)


def _stock_value(date, lots, quotes, marks, ledger):
    total = ZERO
    for lot in lots:
        shares = lot.shares + lot.pending_shares
        if not shares:
            continue
        quote = quotes.get((date, lot.code))
        if quote and quote.status == "trading":
            marks[lot.code] = quote.close
        elif quote is None:
            ledger.gaps.add((date, lot.code, "missing_position_mark"))
            return None
        if lot.code not in marks:
            ledger.gaps.add((date, lot.code, "missing_position_mark"))
            return None
        total += shares * marks[lot.code]
    return money(total)


def simulate_stock(sessions, signals, quotes, actions, initial, costs, model, *,
                   hold_days=5, sleeve_weight=D("0.20"), fractional_shares="reject",
                   unresolved_events=frozenset(), reference_adjustments=None):
    """T-close signal, T+1 opening buy, T+5 closing sell with settlement retries."""
    if len(sessions) < 2 or sessions != sorted(set(sessions)):
        raise BacktestDataError("股票模拟须包含至少两个按顺序排列的唯一交易日")
    if hold_days < 2 or not ZERO < sleeve_weight <= ONE:
        raise BacktestDataError("持有期须至少两天且资金比例须在 (0,1]")
    if fractional_shares not in {"reject", "floor"}:
        raise BacktestDataError("未知零碎股份处理方式")
    check_actions(actions, sessions)
    reference_adjustments = reference_adjustments or {}
    ledger = Ledger(model)
    ledger.peak = cash = previous_equity = initial
    receivable = ZERO
    lots = []
    marks = {}
    recorded = defaultdict(list)
    ex_actions = defaultdict(list)
    payments = defaultdict(list)
    listings = defaultdict(list)
    for event in actions:
        recorded[event.record_date].append(event)
        ex_actions[event.ex_date].append(event)
    entitlement = {}

    for i, date in enumerate(sessions):
        events = ex_actions[date]
        event_codes = {event.code for event in events}
        # Reconcile the exchange reference on dates where a live holding can
        # change value. An unexplained discontinuity must not become profit or loss.
        carried_codes = {lot.code for lot in lots if lot.shares or lot.pending_shares}
        candidates = signals.get(sessions[i - 1]) if i else ()
        for code in carried_codes | set(candidates or ()):
            if (date, code) in unresolved_events:
                ledger.gaps.add((date, code, "unresolved_corporate_action"))
            today = quotes.get((date, code))
            previous_quote = quotes.get((sessions[i - 1], code)) if i else None
            prior = (previous_quote.close if previous_quote and previous_quote.close > ZERO
                     else marks.get(code))
            adjustment = reference_adjustments.get((date, code))
            if adjustment and code in carried_codes:
                ledger.events.append(dict(date=date, code=code, event="rights_not_subscribed",
                                          source=adjustment))
            if (today and prior and today.status == "trading" and code not in event_codes and not adjustment
                    and abs(today.reference - prior) > D("0.02")):
                ledger.gaps.add((date, code, "unexplained_reference_change"))
        for event in events:
            for lot, shares in entitlement.pop(event, []):
                dividend = money(shares * event.cash_per_share * (ONE - costs.dividend_tax))
                bonus = shares * event.shares_per_share
                fractional = bonus - int(bonus)
                if fractional and fractional_shares == "reject":
                    ledger.gaps.add((date, lot.code, "fractional_share_allocation"))
                receivable += dividend
                lot.pending_shares += int(bonus)
                payments[event.pay_date].append(dividend)
                listings[event.list_date].append((lot, int(bonus)))
                ledger.events.append(dict(date=date, code=lot.code, signal_date=lot.signal_date,
                                          event="ex_date", dividend_receivable=dividend, new_shares=int(bonus),
                                          fractional_shares=fractional))
            if event.code in marks:
                marks[event.code] = (marks[event.code] - event.cash_per_share) / (ONE + event.shares_per_share)
        for lot, shares in listings.pop(date, []):
            lot.pending_shares -= shares
            lot.shares += shares
        if i:
            previous = sessions[i - 1]
            if candidates is None:
                ledger.gaps.add((previous, "", "missing_signal"))
            elif candidates and previous_equity is not None:
                budget = min(cash, previous_equity * sleeve_weight) / len(candidates)
                exit_date = sessions[i + hold_days - 1] if i + hold_days <= len(sessions) else None
                for code in candidates:
                    quote = quotes.get((date, code))
                    price, cap, reason = ledger.capacity(date, code, 1, "open", quote,
                                                        quotes.get((previous, code)), CENT)
                    minimum, increment = _buy_lot(code)
                    requested = 0
                    if quote and quote.reference > ZERO:
                        requested = _size_for_cash(int(budget / quote.reference), budget,
                                                   quote.reference, costs, minimum, increment)
                    filled = _size_for_cash(min(requested, cap), min(budget, cash), price, costs,
                                            minimum, increment) if price and requested else 0
                    fee = costs.fee(money(filled * price), True) if filled else ZERO
                    if filled:
                        cash -= money(filled * price) + fee
                        lots.append(StockLot(code, previous, date, exit_date, filled))
                    ledger.order(date, code, previous, "open", 1, requested, filled,
                                 price=price if filled else None, fee=fee,
                                 reference=quote.open if quote and filled else None,
                                 reason=reason or ("board_lot_cash_or_liquidity" if filled < requested or not filled else None))
                    ledger.orders[-1]["session_close"] = quote.close if filled else None
            elif candidates:
                ledger.gaps.add((date, "", "unknown_prior_equity"))

        for lot in lots:
            if not lot.shares or not lot.exit_date or date < lot.exit_date or date <= lot.entry_date:
                continue
            quote = quotes.get((date, lot.code))
            previous_quote = quotes.get((sessions[i - 1], lot.code))
            price, cap, reason = ledger.capacity(date, lot.code, -1, "close", quote, previous_quote, CENT)
            requested = lot.shares
            filled = min(requested, cap)
            if 0 < filled < requested:
                minimum, increment = _buy_lot(lot.code)
                filled = minimum + (filled - minimum) // increment * increment if filled >= minimum else 0
            fee = costs.fee(money(filled * price), False) if filled else ZERO
            if filled:
                cash += money(filled * price) - fee
                lot.shares -= filled
            ledger.order(date, lot.code, lot.signal_date, "close", -1, requested, filled,
                         price=price if filled else None, fee=fee,
                         reference=quote.close if quote and filled else None,
                         reason=reason or ("liquidity_cap" if filled < requested else None))

        # Treat pay-date cash as available for new orders from the next session.
        paid = sum(payments.pop(date, []), ZERO)
        cash += paid
        receivable -= paid
        if paid:
            ledger.events.append(dict(date=date, event="dividend_payment", cash=paid))
        for event in recorded[date]:
            entitlement[event] = [(lot, lot.shares) for lot in lots if lot.code == event.code and lot.shares]
        lots = [lot for lot in lots if lot.shares or lot.pending_shares or
                any(lot is eligible for records in entitlement.values() for eligible, _ in records)]
        stock_value = _stock_value(date, lots, quotes, marks, ledger)
        previous_equity = cash + receivable + stock_value if stock_value is not None else None
        ledger.mark(date, cash, previous_equity, stock_value=stock_value, dividend_receivable=receivable,
                    open_lots=sum(bool(lot.shares or lot.pending_shares) for lot in lots))
    holdings = [asdict(lot) for lot in lots if lot.shares or lot.pending_shares]
    return ledger.result(initial, holdings=holdings)


@dataclass(frozen=True)
class FuturesBar:
    quote: Quote
    settlement: Decimal
    terms: FuturesTerms
    expiry: str
    delivery_settlement: Decimal | None = None
    # Rates active at the opening auction must already be known before it.
    rates_known: bool = True


@dataclass(frozen=True)
class ContractSelection:
    contract: str
    known_date: str


def simulate_futures(sessions, exposures, bars, selections, initial, model, *,
                     hold_days=1, sleeve_weight=ONE, fixed_contracts=None, daily_nav_fee=None,
                     fixed_fee_per_side=None):
    """Simulate individual contracts. Use a deferred contract for a sleeve near expiry."""
    if len(sessions) < 2 or sessions != sorted(set(sessions)):
        raise BacktestDataError("期货模拟须包含至少两个按顺序排列的唯一交易日")
    if hold_days < 1 or not ZERO < sleeve_weight <= ONE:
        raise BacktestDataError("期货持有期或资金比例无效")
    if fixed_contracts is not None and (type(fixed_contracts) is not int or fixed_contracts <= 0):
        raise BacktestDataError("固定期货手数须为正整数")
    if daily_nav_fee is not None and not ZERO <= daily_nav_fee < ONE:
        raise BacktestDataError("净值日费率必须介于 0 和 1 之间")
    if fixed_fee_per_side is not None and (
            not fixed_fee_per_side.is_finite() or fixed_fee_per_side < ZERO or daily_nav_fee is not None):
        raise BacktestDataError("每手单边费用须为非负金额，且不能与净值日费同时使用")
    ledger = Ledger(model)
    ledger.peak = cash = initial
    positions = []
    margin = ZERO
    equity_known = True

    for i, date in enumerate(sessions):
        opening_equity = cash if equity_known else None
        if i:
            previous = sessions[i - 1]
            exposure = exposures.get(previous)
            if exposure is None:
                ledger.gaps.add((previous, "", "missing_signal"))
            elif exposure:
                if hold_days == 1 and positions:
                    ledger.events.append(dict(date=date, signal_date=previous, event="entry_skipped_open_position"))
                elif equity_known and cash > margin:
                    exit_date = sessions[i + hold_days - 1: i + hold_days]
                    cash -= _enter_future(date, previous, exit_date, exposure, cash, margin, sleeve_weight,
                                          fixed_contracts, bars, selections, positions, ledger,
                                          daily_nav_fee is not None, fixed_fee_per_side)

        if daily_nav_fee is not None and positions and opening_equity is not None:
            fee = money(max(ZERO, opening_equity) * daily_nav_fee)
            cash -= fee
            ledger.fees += fee
            ledger.events.append(dict(date=date, event="daily_nav_fee", fee=fee, cash=-fee))
        remaining = []
        margin = ZERO
        equity_known = True
        notional = ZERO
        for position in positions:
            bar = bars.get((date, position.contract))
            if bar is None:
                ledger.gaps.add((date, position.contract, "missing_futures_settlement"))
                remaining.append(position)
                equity_known = False
                continue
            if date > bar.expiry:
                ledger.gaps.add((date, position.contract, "expired_open_position"))
                remaining.append(position)
                equity_known = False
                continue
            terms = bar.terms
            if not bar.rates_known:
                ledger.gaps.add((date, position.contract, "missing_futures_terms"))
                equity_known = False
            expiry = date == bar.expiry
            active_exit = position.exit_date is not None and date >= position.exit_date
            margin_call = cash < 0 or (ledger.nav and ledger.nav[-1]["margin_call"])
            filled = 0
            if active_exit or margin_call:
                previous_bar = bars.get((sessions[i - 1], position.contract))
                side = -1 if position.contracts > 0 else 1
                price, cap, reason = ledger.capacity(date, position.contract, side, "close", bar.quote,
                                                    previous_bar.quote if previous_bar else None, terms.tick)
                requested = abs(position.contracts)
                filled = min(cap, requested) if bar.rates_known else 0
                closing_rate = terms.close_today_bps if position.entry_date == date else terms.close_bps
                impact = money(abs(price - bar.quote.close) * filled * terms.multiplier) if filled else ZERO
                price = bar.quote.close
                fee = _futures_fee(filled, price, terms.multiplier, closing_rate,
                                   daily_nav_fee is not None, fixed_fee_per_side)
                if filled:
                    cash += money((-side * filled) * (price - position.basis) * terms.multiplier) - fee - impact
                    position.contracts += side * filled
                ledger.order(date, position.contract, position.signal_date, "close", side,
                             requested, filled, price=price if filled else None, fee=fee,
                             reference=bar.quote.close if filled else None,
                             units=terms.multiplier, impact=impact, reason=reason or ("liquidity_cap" if filled < requested else None))
            if not position.contracts:
                continue
            if expiry and bar.delivery_settlement is None:
                ledger.gaps.add((date, position.contract, "missing_delivery_settlement"))
                remaining.append(position)
                equity_known = False
                continue
            mark = bar.delivery_settlement if expiry else bar.settlement
            variation = money(position.contracts * (mark - position.basis) * terms.multiplier)
            fee = _futures_fee(abs(position.contracts), mark, terms.multiplier, terms.delivery_bps,
                               daily_nav_fee is not None, fixed_fee_per_side) if expiry else ZERO
            cash += variation - fee
            ledger.fees += fee
            ledger.events.append(dict(date=date, code=position.contract, signal_date=position.signal_date,
                                      event="delivery" if expiry else "settlement", cash=variation - fee,
                                      price=mark, fee=fee))
            if not expiry:
                position.basis = mark
                gross = abs(position.contracts) * mark * terms.multiplier
                margin += money(gross * terms.margin)
                notional += money(gross)
                remaining.append(position)
        positions = remaining
        margin_call = equity_known and cash < margin
        if margin_call:
            ledger.events.append(dict(date=date, event="margin_call", shortfall=money(margin - cash)))
        ledger.mark(date, cash, cash if equity_known else None, margin=margin if equity_known else None,
                    free_cash=money(cash - margin) if equity_known else None, margin_call=margin_call,
                    gross_notional=notional if equity_known else None)
    return ledger.result(initial, holdings=[asdict(position) for position in positions])


def _futures_fee(contracts, price, multiplier, rate_bps, use_nav_fee, fixed_fee_per_side):
    if use_nav_fee or not contracts:
        return ZERO
    fee_per_contract = price * multiplier * rate_bps / BPS if fixed_fee_per_side is None else fixed_fee_per_side
    return money(contracts * fee_per_contract)


def _enter_future(date, previous, exits, exposure, cash, margin, sleeve_weight, fixed_contracts,
                  bars, selections, positions, ledger, use_nav_fee=False, fixed_fee_per_side=None):
    chosen = selections.get(date)
    if chosen is None or not chosen.known_date <= previous:
        ledger.gaps.add((date, "", "missing_prior_contract_selection"))
        return ZERO
    code = chosen.contract
    bar = bars.get((date, code))
    previous_bar = bars.get((previous, code))
    if not bar or not previous_bar or not bar.rates_known:
        ledger.gaps.add((date, code, "missing_futures_entry_data"))
        return ZERO
    exit_date = exits[0] if exits else None
    if date > bar.expiry or (exit_date and exit_date > bar.expiry):
        ledger.gaps.add((date, code, "contract_expires_before_exit"))
        return ZERO
    terms = bar.terms
    side = 1 if exposure > ZERO else -1
    # Use the pre-auction reference, not the realized opening price, to size the request.
    contract_value = bar.quote.reference * terms.multiplier
    requested = (fixed_contracts if fixed_contracts is not None
                 else int(abs(exposure) * cash * sleeve_weight / contract_value))
    price, cap, reason = ledger.capacity(date, code, side, "open", bar.quote, previous_bar.quote, terms.tick)
    filled = 0
    fee = ZERO
    impact = ZERO
    if requested and price:
        # Account for the modeled execution cost separately from the exchange auction price.
        unit_impact = abs(price - bar.quote.open) * terms.multiplier
        price = bar.quote.open
        value = price * terms.multiplier
        available = max(ZERO, cash - margin)
        unit_fee = ZERO if use_nav_fee else value * terms.open_bps / BPS
        if fixed_fee_per_side is not None:
            unit_fee = fixed_fee_per_side
        requirement = value * terms.margin + unit_fee + unit_impact
        filled = min(requested, cap, int(available / requirement))
        fee = money(filled * unit_fee)
        impact = money(unit_impact * filled)
        if filled and money(value * filled * terms.margin) + fee + impact > available:
            filled -= 1
            impact = money(unit_impact * filled)
            fee = money(filled * unit_fee)
        if filled:
            positions.append(FuturesPosition(code, side * filled, price, date, exit_date, previous))
    ledger.order(date, code, previous, "open", side, requested, filled, price=price if filled else None,
                 reference=bar.quote.open if filled else None, fee=fee, units=terms.multiplier, impact=impact,
                 reason=reason or ("below_one_contract" if not requested else
                                   "margin_or_liquidity" if filled < requested else None))
    if not requested:
        ledger.orders[-1]["equity_for_one_contract"] = money(contract_value / (abs(exposure) * sleeve_weight))
    return fee + impact
