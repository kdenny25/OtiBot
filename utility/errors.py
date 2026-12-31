"""Turn exceptions into one plain sentence the web pages can show.

Raw exception text (connection pools, proxy errors, URLs) means nothing to
someone using the app, so network failures become "Couldn't reach Kraken..."
and unexpected errors become a short generic line. The full exception still
goes to the server log. Messages the app raises on purpose (ValueError and
RuntimeError with words written for people) pass through unchanged.
"""
import logging
import re

log = logging.getLogger('otibot')

# host fragment -> name people know
SERVICES = [
    ('kraken', 'Kraken'),
    ('coinbase', 'Coinbase'),
    ('yahoo', 'Yahoo Finance'),
    ('binance', 'Binance'),
    ('alpaca', 'Alpaca'),
]

# words that only show up in low-level network errors
NETWORK_SIGNS = ('HTTPSConnectionPool', 'HTTPConnectionPool', 'Max retries exceeded', 'ProxyError',
                 'ConnectionError', 'Connection refused', 'Connection reset', 'Failed to establish',
                 'Failed to perform', 'Could not resolve host', 'NameResolutionError', 'timed out',
                 'Read timed out', 'SSLError', 'Tunnel connection failed', 'curl: (', 'Too Many Requests')


def service_name(text):
    low = (text or '').lower()
    for fragment, name in SERVICES:
        if fragment in low:
            return name
    return None


def looks_like_network(text):
    return any(sign in (text or '') for sign in NETWORK_SIGNS)


def is_network_error(e):
    try:
        import requests
        if isinstance(e, requests.exceptions.RequestException):
            return True
    except ImportError:
        pass
    if isinstance(e, (ConnectionError, TimeoutError)):
        return True
    return looks_like_network(str(e))


def network_message(text):
    name = service_name(text) or 'the data provider'
    if re.search(r'\b429\b|Too Many Requests|rate limit', text, re.I):
        return f'{name} is limiting requests right now. Wait a minute and try again.'
    return f"Couldn't reach {name}. Check the internet connection and try again in a minute."


def friendly(e, context=None):
    """One sentence for the page. Logs the full exception."""
    text = str(e)
    if is_network_error(e):
        log.warning('%s: %s', context or 'network error', text)
        return network_message(text)
    if isinstance(e, (ValueError, RuntimeError)) and text:
        return text
    log.exception('%s: %s', context or 'unexpected error', text, exc_info=e)
    return 'Something went wrong on the server. The details are in the server log.'
