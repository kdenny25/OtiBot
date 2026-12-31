# The six agents. Each setup runs left to right:
# scan -> volume -> risk check -> size -> execute -> log
# Every call is logged with its reason, including the ones that say no.
import time as _time
from datetime import datetime, timezone

import numpy as np

from agent_module.sessions import NEW_YORK

from agent_module.rules import SIDES, describe, entry_signals, exit_reason


class ScanAgent:
    """ Picks the most traded USD pairs, or stocks, and notices new listings. """
    name = 'SCAN'
    pairs_ttl = 3600

    def __init__(self, config, market, store):
        self.config = config
        self.market = market
        self.store = store
        self.pairs = {}
        self.pairs_loaded = 0

    def run(self, now):
        """
        :return:
            (list, dict): watched pair keys, tickers for every USD pair
        """
        new = []
        if not self.pairs or _time.time() - self.pairs_loaded > self.pairs_ttl:
            pairs = self.market.usd_pairs()
            known = set(self.store.get('known_pairs', []))
            new = [p for p in pairs if known and p not in known]
            self.store.set('known_pairs', sorted(pairs))
            self.pairs, self.pairs_loaded = pairs, _time.time()

        tickers = self.market.tickers(list(self.pairs))
        ranked = sorted(tickers, key=lambda p: tickers[p]['quote_volume'], reverse=True)
        watched = ranked[:self.config.max_pairs]
        for pair in new:
            self.store.log(now, self.name, 'PASS', self.pairs[pair], 'new listing')
            if pair in tickers and pair not in watched:
                watched.append(pair)

        noun = 'stocks' if self.config.market == 'stocks' else 'USD pairs'
        self.store.log(now, self.name, 'PASS', None,
                       f'watching {len(watched)} of {len(self.pairs)} {noun}')
        return watched, tickers


def trading_day(now_ts, market):
    """ The day a trade at now_ts counts toward: the UTC date, or the New York date for stocks. """
    tz = NEW_YORK if market == 'stocks' else timezone.utc
    return datetime.fromtimestamp(now_ts, tz).date().isoformat()


def volume_spike(candles, lookback):
    """
    :return:
        float: last closed candle volume / median volume of the lookback before it
    """
    if len(candles) < lookback + 1:
        return 0.0
    baseline = np.median(candles['volume'].iloc[-lookback - 1:-1])
    if baseline <= 0:
        return 0.0
    return candles['volume'].iloc[-1] / baseline


class VolumeAgent:
    """
    Passes pairs whose last candle traded far above normal and closed green,
    or red with shorting on, and with the stricter settings on, hadn't
    already run and held its move. With entry_signal 'dip' it passes quiet
    closes under the lower Bollinger band instead.
    """
    name = 'VOLUME'

    def __init__(self, config, market, store):
        self.config = config
        self.market = market
        self.store = store

    def run(self, now, pairs, names):
        """
        :return:
            list: (pair, side) to trade, side 1 to buy and -1 to short
        """
        passed = []
        for pair in pairs:
            candles = self.market.candles(pair, self.config.candle_interval)
            if len(candles) < max(self.config.spike_lookback, self.config.dip_window) + 2:
                continue
            row = entry_signals(candles, self.config).iloc[-1]
            if row['signal'] is None:
                continue
            side = SIDES.get(row['signal'])
            self.store.log(now, self.name, 'PASS' if side else 'SKIP', names[pair], describe(row, self.config))
            if side:
                passed.append((pair, side))

        if not passed:
            self.store.log(now, self.name, 'WAIT', None,
                           'no quiet dips under the lower band' if self.config.entry_signal == 'dip'
                           else f'no spikes over {self.config.min_spike:g}x')
        return passed


class RiskAgent:
    """
    Stands in for the rug check. On an exchange the token can't rug, so this
    filters out pairs too thin to get in and out of at a fair price.
    """
    name = 'RISK CHECK'

    def __init__(self, config, store):
        self.config = config
        self.store = store

    def run(self, now, pair, ticker, name):
        mid = (ticker['bid'] + ticker['ask']) / 2
        spread = (ticker['ask'] - ticker['bid']) / mid if mid else 1
        if ticker['quote_volume'] < self.config.min_quote_volume:
            self.store.log(now, self.name, 'SKIP', name,
                           f'only ${ticker["quote_volume"]:,.0f} traded in 24h')
            return False
        if spread > self.config.max_spread:
            self.store.log(now, self.name, 'SKIP', name, f'spread {spread:.2%}')
            return False
        self.store.log(now, self.name, 'PASS', name, f'spread {spread:.2%}')
        return True


class SizeAgent:
    """ Sizes so a stop loss costs risk_per_trade of equity, capped per pair. """
    name = 'SIZE'
    min_order = 10.0

    def __init__(self, config, store):
        self.config = config
        self.store = store

    def run(self, now, name, broker, equity):
        c = self.config
        if len(broker.positions) + len(broker.orders) >= c.max_open_positions:
            self.store.log(now, self.name, 'SKIP', name, f'{c.max_open_positions} positions already open')
            return 0.0
        value = min(equity * c.risk_per_trade / c.stop_loss,
                    equity * c.max_position_pct,
                    broker.free_cash() / (1 + c.taker_fee))
        if value < self.min_order:
            self.store.log(now, self.name, 'SKIP', name, f'${value:,.2f} is below the minimum order')
            return 0.0
        self.store.log(now, self.name, 'PASS', name, f'${value:,.2f} ({value / equity:.1%} of balance)')
        return value


class ExecuteAgent:
    """
    Places paper orders and closes them on take profit, stop, trailing stop,
    a trade that went nowhere, or time.
    """
    name = 'EXECUTE'

    def __init__(self, config, store, broker):
        self.config = config
        self.store = store
        self.broker = broker

    def enter(self, now, now_ts, pair, name, ticker, value, side=1):
        verb = 'buy' if side == 1 else 'short'
        day = trading_day(now_ts, self.config.market)
        count = self.store.get('entries_today', {})
        self.store.set('entries_today', {day: count.get(day, 0) + 1})
        if self.config.limit_orders:
            # wait on our side of the spread: a buy at the bid, a short at the ask
            price = ticker['bid'] if side == 1 else ticker['ask']
            order = self.broker.place_limit(now, now_ts, pair, name, price, value, side)
            self.store.log(now, self.name, 'WAIT', name,
                           f'limit {verb} ${value:,.2f} @ {order["price"]:.8g}')
            return
        pos = self.broker.open(now, now_ts, pair, name, ticker, value, side)
        self.store.log(now, self.name, 'ENTER', name,
                       f'{"" if side == 1 else "short "}${value:,.2f} @ {pos["entry_price"]:.8g}')

    def cool_down(self, pair, trade, now_ts):
        """ After a losing trade, keeps the pair out for loss_cooldown_minutes. """
        if self.config.loss_cooldown_minutes and trade['pnl'] < 0:
            until = self.store.get('cooldown', {})
            until[pair] = now_ts + self.config.loss_cooldown_minutes * 60
            self.store.set('cooldown', {p: t for p, t in until.items() if t > now_ts})

    def blocked(self, pair, now_ts):
        """
        :return:
            str: why a new trade in pair has to wait (the daily limit or a
                 cooldown after a loss), or None
        """
        c = self.config
        if c.max_trades_per_day:
            day = trading_day(now_ts, c.market)
            done = self.store.get('entries_today', {}).get(day, 0)
            if done >= c.max_trades_per_day:
                return f'{done} trade{"" if done == 1 else "s"} today, the daily limit'
        until = self.store.get('cooldown', {}).get(pair)
        if c.loss_cooldown_minutes and until and until > now_ts:
            return f'lost on its last trade, cooling down {(until - now_ts) / 60:.0f} more min'
        return None

    def exit_reason(self, pos, price, now_ts):
        return exit_reason(pos, price, now_ts, self.config)

    def close_all(self, now, now_ts, tickers, reason='market close'):
        """ Cancels waiting limit orders and closes every trade at market, e.g. before the stock market shuts. """
        for pair in list(self.broker.orders):
            order = self.broker.cancel(pair)
            self.store.log(now, self.name, 'SKIP', order['symbol'], f'limit cancelled, {reason}')
        for pair, pos in list(self.broker.positions.items()):
            ticker = tickers.get(pair)
            if ticker is None:
                continue
            trade = self.broker.close(now, now_ts, pair, ticker, reason)
            self.cool_down(pair, trade, now_ts)
            sign = '+' if trade['pnl'] >= 0 else '-'
            self.store.log(now, self.name, 'EXIT', pos['symbol'], f'{sign}${abs(trade["pnl"]):,.2f} {reason}')

    def manage(self, now, now_ts, tickers):
        filled, cancelled = self.broker.check_orders(now, now_ts, tickers)
        for pair, pos in filled:
            self.store.log(now, self.name, 'ENTER', pos['symbol'],
                           f'limit {"buy" if pos["side"] == 1 else "short"} filled '
                           f'${pos["cost"]:,.2f} @ {pos["entry_price"]:.8g}')
        for pair, order in cancelled:
            self.store.log(now, self.name, 'SKIP', order['symbol'],
                           f'limit not filled in {self.config.limit_wait_minutes} min, cancelled')

        for pair, pos in list(self.broker.positions.items()):
            ticker = tickers.get(pair)
            if ticker is None:
                continue
            self.broker.mark(pair, ticker)
            side = pos.get('side', 1)
            reason = self.exit_reason(pos, self.broker.close_price(pos, ticker), now_ts)
            if reason:
                # a take profit rests on the book as a limit order, so it fills at its price
                limit = pos['entry_price'] * (1 + side * self.config.take_profit) \
                    if reason == 'take profit' and self.config.limit_orders else None
                trade = self.broker.close(now, now_ts, pair, ticker, reason, limit=limit)
                self.cool_down(pair, trade, now_ts)
                sign = '+' if trade['pnl'] >= 0 else '-'
                self.store.log(now, self.name, 'EXIT', pos['symbol'],
                               f'{sign}${abs(trade["pnl"]):,.2f} {reason}')


class LogAgent:
    """ Closes each cycle with the balance so the equity curve has a point. """
    name = 'LOG'

    def __init__(self, store):
        self.store = store

    def run(self, now, equity, open_positions):
        self.store.add_equity(now, equity)
        self.store.log(now, self.name, 'PASS', None,
                       f'balance ${equity:,.2f}, {open_positions} open')
