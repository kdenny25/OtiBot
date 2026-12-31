# Dip buying, fewer trades, holding days back while tuning and the
# Strategy Lab's luck tests.
import numpy as np
import pandas as pd
import pytest
from flask import Flask
from flask_socketio import SocketIO

from agent_module import AgentConfig, Pipeline
from agent_module import history
from agent_module.checks import best_day, hold_return, random_twins, run_checks, split, stressed, window
from agent_module.rules import DIP, PANIC, entry_signals
from agent_module.simulate import simulate
from agent_module.store import Store
from tests.test_agents import FakeMarket, make_candles
from tests.test_tuning import candles, trend

QUIET = [(100, 100, 10)] * 24


def wavy(n, seed=1, start=100.0, vol=0.004):
    """ A random walk with ordinary volume, 5 minutes apart. """
    rng = np.random.default_rng(seed)
    closes = start * np.cumprod(1 + rng.normal(0, vol, n))
    opens = np.r_[start, closes[:-1]]
    return candles(list(zip(opens, closes, rng.uniform(8, 12, n))))


# dip buying

def dip_signal(rows, **settings):
    return entry_signals(candles(rows), AgentConfig(entry_signal='dip', **settings))['signal'].iloc[-1]


def test_dip_buys_a_quiet_drop_under_the_band():
    wiggle = [(100, 100 + (i % 2 - 0.5) * 0.2, 10) for i in range(24)]
    assert dip_signal(wiggle + [(100, 98, 10)]) == DIP
    assert dip_signal(wiggle + [(100, 98, 80)]) == PANIC
    assert dip_signal(wiggle + [(100, 100.05, 10)]) is None
    assert dip_signal(wiggle + [(100, 98, 10)], dip_below=0.05) is None


def test_dip_agent_passes_a_dip():
    class DipMarket(FakeMarket):
        def candles(self, pair, interval):
            df = make_candles([10.0] * 30, last_open=100.0, last_close=97.0)
            df.loc[:28, 'close'] = [100 + (i % 2 - 0.5) * 0.2 for i in range(29)]
            return df

    p = Pipeline(DipMarket(), Store(':memory:'), AgentConfig(entry_signal='dip'))
    p.run_cycle(now_ts=1000)
    assert 'XETHZUSD' in p.broker.positions
    assert p.state()['pipeline'][1]['label'] == 'quiet dips'


def test_simulate_buys_dips():
    pair = wavy(600)
    result = simulate({'ETH/USD': pair}, AgentConfig(min_quote_volume=0, entry_signal='dip'))
    assert result['stats']['trades'] > 0
    assert all(t['side'] == 'long' for t in result['trades'])


def test_unknown_entry_signal_is_refused():
    with pytest.raises(ValueError):
        AgentConfig().update({'entry_signal': 'moon'})


# fewer trades

def test_daily_limit_caps_trades():
    pairs = {f'P{k}/USD': wavy(2 * 288, seed=k) for k in range(6)}
    free = simulate(pairs, AgentConfig(min_quote_volume=0, entry_signal='dip'))
    capped = simulate(pairs, AgentConfig(min_quote_volume=0, entry_signal='dip', max_trades_per_day=2))
    per_day = pd.Series([t['entry_time'][:10] for t in capped['trades']]).value_counts()
    assert free['stats']['trades'] > capped['stats']['trades'] and per_day.max() <= 2


def test_cooldown_skips_a_pair_after_a_loss():
    pair = trend(200, step=-0.002, spike_at={30, 40, 50, 60})
    base = AgentConfig(min_quote_volume=0, stop_loss=0.005)
    free = simulate({'ETH/USD': pair}, base)
    cooled = simulate({'ETH/USD': pair}, AgentConfig(min_quote_volume=0, stop_loss=0.005, loss_cooldown_minutes=120))
    assert free['stats']['trades'] > cooled['stats']['trades'] >= 1


def test_live_agents_respect_the_daily_limit_and_cooldown():
    p = Pipeline(FakeMarket(), Store(':memory:'), AgentConfig(max_trades_per_day=1, loss_cooldown_minutes=60))
    p.market.spiking = {'XETHZUSD', 'SOLUSD'}
    p.run_cycle(now_ts=1000)
    assert len(p.broker.positions) == 1
    assert 'daily limit' in p.store.recent_events(40, 'RISK CHECK')[0]['detail']

    # the limit resets the next UTC day
    assert p.execute.blocked('SOLUSD', 1000) == '1 trade today, the daily limit'
    assert p.execute.blocked('SOLUSD', 1000 + 86400) is None

    p.execute.cool_down('SOLUSD', {'pnl': -1.0}, 90000)
    assert 'cooling down 60 more min' in p.execute.blocked('SOLUSD', 90000)
    assert p.execute.blocked('SOLUSD', 90000 + 3601) is None
    p.execute.cool_down('XETHZUSD', {'pnl': 1.0}, 90000)
    assert p.execute.blocked('XETHZUSD', 90000) is None


# holding days back and luck tests

def test_split_keeps_the_last_third_unseen():
    pair = wavy(300)
    tune, unseen, cut = split({'ETH/USD': pair})
    assert len(tune['ETH/USD']) + len(unseen['ETH/USD']) == 300
    assert tune['ETH/USD']['time'].max() < cut <= unseen['ETH/USD']['time'].min()
    assert len(unseen['ETH/USD']) == pytest.approx(100, abs=2)
    assert window({'ETH/USD': pair}, 'all')['ETH/USD'] is pair


def test_random_twins_beat_a_perfect_trade():
    pair = trend(80, step=0.0, spike_at={30}, jump=0.03)
    trade = {'symbol': 'ETH/USD', 'side': 'long', 'entry_time': pair['time'][30].isoformat(),
             'exit_time': pair['time'][30].isoformat(), 'cost': 100.0, 'fees': 0.0, 'pnl': 3.0}
    twins = random_twins({'ETH/USD': pair}, [trade], AgentConfig(slippage=0), spread=0, runs=200)
    assert twins['beaten'] > 0.95 and twins['middle'] == pytest.approx(0, abs=1e-9)
    assert random_twins({'ETH/USD': pair}, [], AgentConfig()) is None


def test_best_day_and_holding():
    trades = [{'exit_time': '2026-01-01T10:00', 'pnl': 8.0}, {'exit_time': '2026-01-02T10:00', 'pnl': 2.0}]
    day = best_day(trades)
    assert day['day'] == '2026-01-01' and day['share'] == pytest.approx(0.8) and day['without'] == 2.0
    assert best_day([{'exit_time': '2026-01-01', 'pnl': -1.0}])['share'] is None
    up, down = trend(10, step=0.01), trend(10, step=-0.01)
    assert hold_return({'A': up, 'B': down}) == pytest.approx(((1.01 ** 10 - 1) + (0.99 ** 10 - 1)) / 2)


def test_stress_doubles_costs():
    config = stressed(AgentConfig())
    assert (config.taker_fee, config.slippage) == (0.008, 0.002)
    assert AgentConfig().taker_fee == 0.004


def test_run_checks():
    pairs = {f'P{k}/USD': wavy(3 * 288, seed=k) for k in range(3)}
    out = run_checks(pairs, AgentConfig(min_quote_volume=0, entry_signal='dip'), runs=100)
    keys = [c['key'] for c in out['checks']]
    assert keys == ['trades', 'stress', 'hold', 'twins', 'best_day', 'fees']
    assert out['stress']['total_return'] < out['stats']['total_return']
    assert 0 <= out['twins']['beaten'] <= 1 and out['passed'] == sum(c['passed'] for c in out['checks'])


def test_checks_route(monkeypatch):
    from agent_module.routes import init_agents
    pipeline = Pipeline(FakeMarket(), Store(':memory:'), AgentConfig())
    app = Flask(__name__, template_folder='../templates')
    init_agents(app, SocketIO(app), pipeline_factory=lambda: pipeline)
    client = app.test_client()
    pairs = {f'P{k}/USD': wavy(3 * 288, seed=k) for k in range(2)}
    for df in pairs.values():
        df['volume'] *= 1e5
    monkeypatch.setattr(history, 'load', lambda: pairs)
    settings = {'entry_signal': 'dip'}

    r = client.post('/api/agents/checks', json={'settings': settings, 'holdout': True}).get_json()
    assert r['holdout'] and r['tune']['days'] == pytest.approx(2, abs=0.1) and r['unseen']['days'] == pytest.approx(1, abs=0.1)
    assert r['stats'] == {k: v for k, v in r['unseen'].items() if k != 'days'}
    assert len(r['checks']) == 6

    r = client.post('/api/agents/checks', json={'settings': settings}).get_json()
    assert not r['holdout'] and 'unseen' not in r and r['days'] == pytest.approx(3, abs=0.1)

    # with holdout the tuning runs only see the first two thirds
    held = client.post('/api/agents/checks', json={'settings': settings, 'holdout': True}).get_json()
    sim = client.post('/api/agents/simulate', json={'settings': settings, 'holdout': True}).get_json()
    whole = client.post('/api/agents/simulate', json={'settings': settings}).get_json()
    assert sim['end'] < held['cut'] < whole['end']

    impact = client.post('/api/agents/impact', json={'settings': settings}).get_json()
    assert not {'confirm_spike', 'short_spikes'} & {x['setting'] for x in impact['rows']}
    row = next(x for x in impact['rows'] if x['setting'] == 'entry_signal')
    assert row['on'] is True and row['value'] == 'spike'
    row = next(x for x in impact['rows'] if x['setting'] == 'max_trades_per_day')
    assert row['on'] is False and row['value'] == 6
