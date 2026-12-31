import re

import pytest
import requests

import app as web
from utility.errors import friendly

RAW = ("HTTPSConnectionPool(host='api.kraken.com', port=443): Max retries exceeded with url: /0/public/OHLC "
       "(Caused by ProxyError('Unable to connect to proxy'))")


def test_network_errors_name_the_service():
    msg = friendly(requests.exceptions.ConnectionError(RAW))
    assert msg == "Couldn't reach Kraken. Check the internet connection and try again in a minute."


def test_raw_text_in_other_errors_is_hidden():
    msg = friendly(RuntimeError("HTTPSConnectionPool(host='api.exchange.coinbase.com', port=443): timed out"))
    assert 'Coinbase' in msg and 'HTTPSConnectionPool' not in msg


def test_rate_limits_say_wait():
    assert 'Wait a minute' in friendly(RuntimeError("429 Too Many Requests for url: https://query2.finance.yahoo.com/x"))


def test_messages_written_for_people_pass_through():
    assert friendly(ValueError('Pick a start and end date')) == 'Pick a start and end date'


def test_unexpected_errors_stay_generic():
    assert 'server log' in friendly(KeyError('close'))


def test_backtest_api_hides_raw_network_errors(monkeypatch):
    from backtest_module import routes as bt_routes

    def boom(body):
        raise requests.exceptions.ConnectionError(RAW)
    monkeypatch.setattr(bt_routes, 'run_backtest', boom)
    resp = web.app.test_client().post('/api/backtest/run', json={})
    assert resp.status_code == 400
    assert resp.get_json()['error'].startswith("Couldn't reach Kraken")


@pytest.mark.parametrize('path', ['/agents/tune', '/stocks/agents/tune', '/backtest', '/stocks/backtest', '/dividends'])
def test_every_form_label_points_at_a_field(path):
    html = web.app.test_client().get(path).get_data(as_text=True)
    labels = re.findall(r'<label class="form-label[^"]*"([^>]*)>', html)
    assert labels and all('for="' in attrs for attrs in labels)
    for target in re.findall(r'<label class="form-label[^"]*" for="([^"$]+)"', html):
        assert f'id="{target}"' in html, target
