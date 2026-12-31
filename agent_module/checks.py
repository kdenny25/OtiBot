# Checks that a backtest result isn't luck, after TradingAgentStack's
# Strategy Lab (tradingagentstack.com/algo-strategies), which runs bots
# forward on paper money and only calls one a Candidate once it has 30+
# trades, is up after stressed costs, beats holding the same coins and
# beats 95% of 1,000 random-entry twins.
#
# Settings tuned on a month always look good on that month. split() holds
# back the last part of the history so settings can be tuned on the first
# part and scored once on days they never saw.
import numpy as np
import pandas as pd

from agent_module.simulate import resample, simulate

def _usd(x):
    return f'{"-" if x < 0 else ""}${abs(x):,.2f}'


HOLDOUT = 1 / 3          # share of the history kept unseen while tuning
TWINS = 1000             # random-entry twins per check
MIN_TRADES = 30
TWIN_BEAT = 0.95
MAX_DAY_SHARE = 0.40
MAX_FEE_SHARE = 0.50
STRESS = 2.0             # fees, slippage and spread multiplied by this in the stress test


def cut_time(candles, holdout=HOLDOUT):
    """ :return: pandas.Timestamp where the unseen part of the history starts """
    first = min(df['time'].min() for df in candles.values())
    last = max(df['time'].max() for df in candles.values())
    return first + (last - first) * (1 - holdout)


def split(candles, holdout=HOLDOUT):
    """
    :return:
        (dict, dict, pandas.Timestamp): candles before the cut (to tune on),
                                        candles from the cut on (unseen) and the cut
    """
    cut = cut_time(candles, holdout)
    tune = {k: df[df['time'] < cut].reset_index(drop=True) for k, df in candles.items()}
    unseen = {k: df[df['time'] >= cut].reset_index(drop=True) for k, df in candles.items()}
    return ({k: df for k, df in tune.items() if len(df)}, {k: df for k, df in unseen.items() if len(df)}, cut)


def window(candles, part, holdout=HOLDOUT):
    """ part 'all', 'tune' (before the cut) or 'unseen' (after it) """
    if part == 'all':
        return candles
    tune, unseen, _ = split(candles, holdout)
    return tune if part == 'tune' else unseen


def random_twins(candles, trades, config, spread=0.001, runs=TWINS, seed=0):
    """
    Each twin keeps every trade's pair, side, size, fees and time held but
    starts it at a random candle, so it shows what the same amount of
    trading makes with no skill in picking the moment.

    :return:
        dict: profit (the real trades), twins (how many), beaten (share of
              twins that made less), middle (the median twin's profit)
              or None without trades
    """
    if not trades:
        return None
    c = config
    stocks = c.market == 'stocks'
    step = pd.Timedelta(minutes=c.candle_interval)
    prices = {}
    for name, df in candles.items():
        df = resample(df, c.candle_interval, stocks).sort_values('time')
        prices[name] = (df['open'].ffill().to_numpy(), df['close'].ffill().to_numpy())
    rng = np.random.default_rng(seed)
    total = np.zeros(runs)
    # each round trip pays the spread and slippage twice, like simulate()
    friction = spread + 2 * c.slippage
    for t in trades:
        opens, closes = prices.get(t['symbol'], (None, None))
        if opens is None or len(opens) < 2:
            continue
        held = int(round((pd.Timestamp(t['exit_time']) - pd.Timestamp(t['entry_time'])) / step))
        held = min(max(held, 0), len(opens) - 1)
        start = rng.integers(0, len(opens) - held, runs)
        side = -1 if t.get('side') == 'short' else 1
        change = side * (closes[start + held] / opens[start] - 1)
        cost = t.get('cost') or 0.0
        total += cost * (change - friction) - t['fees']
    profit = float(sum(t['pnl'] for t in trades))
    return {'profit': profit, 'twins': runs, 'beaten': float((total < profit).mean()),
            'middle': float(np.median(total))}


def best_day(trades):
    """
    :return:
        dict: day (when trades closed), pnl, share (of the total profit, None
              when the total isn't positive) and without (the total without it)
    """
    if not trades:
        return None
    days = pd.Series([t['pnl'] for t in trades],
                     index=[pd.Timestamp(t['exit_time']).date().isoformat() for t in trades]).groupby(level=0).sum()
    day, pnl = days.idxmax(), float(days.max())
    total = float(days.sum())
    return {'day': day, 'pnl': pnl, 'share': pnl / total if total > 0 else None,
            'without': total - pnl, 'days': int((days != 0).sum())}


def hold_return(candles):
    """ Return of putting equal money in every pair or stock at the start and holding to the end. """
    changes = []
    for df in candles.values():
        df = df.sort_values('time')
        first, last = df['open'].dropna(), df['close'].dropna()
        if len(first) and len(last) and first.iloc[0] > 0:
            changes.append(last.iloc[-1] / first.iloc[0] - 1)
    return float(np.mean(changes)) if changes else None


def stressed(config):
    """ The same settings with fees, minimum fees and slippage multiplied by STRESS. """
    values = {k: getattr(config, k) * STRESS for k in ('taker_fee', 'maker_fee', 'min_fee', 'slippage',
                                                       'per_share_fee', 'margin_fee')}
    copy = type(config)(**config.to_dict())
    for k, v in values.items():
        setattr(copy, k, v)
    return copy


def run_checks(candles, config, spread=0.001, result=None, runs=TWINS):
    """
    Scores one backtest the way the Strategy Lab scores a bot.

    :param:
        result (dict): simulate() on these candles and settings, run here when None
    :return:
        dict: stats, twins, best_day, hold (return), stress (stats with
              doubled costs), fee_share and checks: a list of
              {key, label, passed, detail}
    """
    result = result or simulate(candles, config, spread=spread)
    stats, trades = result['stats'], result['trades']
    twins = random_twins(candles, trades, config, spread, runs)
    day = best_day(trades)
    hold = hold_return(candles)
    stress = simulate(candles, stressed(config), spread=spread * STRESS)['stats']
    gross = stats['pnl_before_fees']
    fee_share = stats['fees'] / gross if gross > 0 else None
    ret = stats['total_return']

    checks = [
        {'key': 'trades', 'label': f'{MIN_TRADES}+ trades', 'passed': stats['trades'] >= MIN_TRADES,
         'detail': f'{stats["trades"]} trades'},
        {'key': 'stress', 'label': 'Still up with double fees, slippage and spread',
         'passed': stress['total_return'] > 0, 'detail': f'{stress["total_return"]:+.1%} with double costs'},
        {'key': 'hold', 'label': 'Beats holding the same ' + ('stocks' if config.market == 'stocks' else 'pairs'),
         'passed': hold is not None and ret > hold,
         'detail': 'no prices to compare' if hold is None else f'{ret:+.1%} against {hold:+.1%} for holding'},
        {'key': 'twins', 'label': f'Beats {TWIN_BEAT:.0%} of random-entry twins',
         'passed': bool(twins and twins['beaten'] >= TWIN_BEAT),
         'detail': 'no trades' if not twins else
         f'beats {twins["beaten"]:.0%}; the middle twin made {_usd(twins["middle"])}'},
        {'key': 'best_day', 'label': f'No day over {MAX_DAY_SHARE:.0%} of the profit',
         'passed': bool(day and day['share'] is not None and day['share'] <= MAX_DAY_SHARE),
         'detail': 'no profit' if not day or day['share'] is None else
         f'best day {day["day"]} made {day["share"]:.0%}; without it {_usd(day["without"])}'},
        {'key': 'fees', 'label': f'Fees under {MAX_FEE_SHARE:.0%} of the profit before fees',
         'passed': fee_share is not None and fee_share < MAX_FEE_SHARE,
         'detail': 'no profit before fees' if fee_share is None else f'fees take {fee_share:.0%}'},
    ]
    return {'stats': stats, 'twins': twins, 'best_day': day, 'hold': hold, 'stress': stress,
            'fee_share': fee_share, 'checks': checks, 'passed': sum(ch['passed'] for ch in checks)}
