import json
import threading
from types import SimpleNamespace

import pytest

import fleet_site
from fleet_tunnel import TunnelClient


class Response:
    status = 200

    def __init__(self, chunks=()):
        self.chunks = iter(chunks)
        self.reads = 0
        self.closes = 0

    def close(self):
        self.closes += 1

    def getheaders(self):
        return [('Content-Type', 'application/json')]

    def read(self, size):
        self.reads += 1
        value = next(self.chunks, b'')
        if isinstance(value, BaseException):
            raise value
        return value


@pytest.fixture
def setup(monkeypatch):
    def build(chunks=(), failure=None, close_error=False):
        site = fleet_site.Site.__new__(fleet_site.Site)
        site.lock = threading.RLock()
        worker = {'ip': '192.0.2.1', 'inflight': 0, 'fails': 0}
        site.pcs = {'pc': worker}
        site.conns = {}
        site.fst = SimpleNamespace(_read=lambda: {'nodes': {'pc': {'token': 'test-only'}}})
        site.pick = lambda model, tried: None if tried else 'pc'
        response = Response(chunks)
        connections = []

        class Connection:
            def __init__(self, *args, **kwargs):
                if failure == 'constructor':
                    raise RuntimeError('constructor failed')
                self.closes = 0
                connections.append(self)

            def request(self, *args, **kwargs):
                if failure == 'request':
                    raise RuntimeError('request failed')
                if failure == 'interrupt':
                    raise KeyboardInterrupt()

            def getresponse(self):
                if failure == 'response':
                    raise RuntimeError('response failed')
                return response

            def close(self):
                self.closes += 1
                if close_error:
                    raise RuntimeError('close failed')

        if failure == 'headers':
            def bad_headers():
                raise RuntimeError('headers failed')
            response.getheaders = bad_headers
        monkeypatch.setattr(fleet_site.http.client, 'HTTPConnection', Connection)
        return site, worker, response, connections
    return build


def handle(site):
    return site.handle('POST', '/api/generate', {}, b'{}')


def assert_released(site, worker, connections):
    assert worker['inflight'] == 0
    assert not site.conns.get('pc')
    assert all(c.closes == 1 for c in connections)


class Socket:
    def __init__(self, fail=None, callback=None):
        self.frames = []
        self.fail = fail
        self.callback = callback

    def send_text(self, text):
        frame = json.loads(text)
        self.frames.append(frame)
        if self.callback:
            self.callback(frame)
        if frame['t'] == self.fail:
            raise RuntimeError('send failed')


def relay(site, socket, client=None):
    owners = []
    def handler(*args):
        result = handle(site)
        owners.append(result[2])
        return result
    client = client or TunnelClient('', {}, handler, lambda: {})
    client.handler = handler
    client._one(socket, {'id': 'r', 'm': 'POST', 'p': '/api/generate'})
    assert 'r' not in client.cancelled
    return owners


def test_unstarted_owner_and_repeated_close(setup):
    site, worker, response, connections = setup([b'payload'])
    _, _, owner = handle(site)
    assert worker['inflight'] == 1
    owner.close()
    owner.close()
    assert list(owner) == []
    assert response.reads == 0
    assert_released(site, worker, connections)


@pytest.mark.parametrize('fail', ['head', 'chunk', 'end', None])
def test_relay_releases_for_send_failure_and_eof(setup, fail):
    site, worker, response, connections = setup([b'a', b'b'])
    socket = Socket(fail)
    owners = relay(site, socket)
    assert owners[0].closed
    assert_released(site, worker, connections)
    if fail == 'head':
        assert response.reads == 0
    if fail is None:
        assert [f['t'] for f in socket.frames] == ['head', 'chunk', 'chunk', 'end']


@pytest.mark.parametrize('failure', ['constructor', 'request', 'response', 'headers'])
def test_setup_failure_releases(setup, failure):
    site, worker, _, connections = setup(failure=failure)
    assert handle(site)[0] == 503
    assert_released(site, worker, connections)


def test_setup_base_exception_releases_and_propagates(setup):
    site, worker, _, connections = setup(failure='interrupt')
    with pytest.raises(KeyboardInterrupt):
        handle(site)
    assert_released(site, worker, connections)


@pytest.mark.parametrize('close_error', [False, True])
def test_read_failure_keeps_original_error(setup, close_error):
    site, worker, _, connections = setup([RuntimeError('read failed')], close_error=close_error)
    _, _, owner = handle(site)
    with pytest.raises(RuntimeError, match='read failed'):
        next(owner)
    owner.close()
    assert_released(site, worker, connections)


def test_cancel_after_headers_does_not_read(setup):
    site, worker, response, connections = setup([b'a'])
    client = TunnelClient('', {}, None, lambda: {})
    socket = Socket(callback=lambda f: client.cancelled.add('r'))
    owners = relay(site, socket, client)
    assert owners[0].closed
    assert response.reads == 0
    assert [f['t'] for f in socket.frames] == ['head']
    assert_released(site, worker, connections)


def test_cancel_between_chunks_does_not_read_again(setup):
    site, worker, response, connections = setup([b'a', b'b'])
    client = TunnelClient('', {}, None, lambda: {})
    socket = Socket(callback=lambda f: client.cancelled.add('r') if f['t'] == 'chunk' else None)
    relay(site, socket, client)
    assert response.reads == 1
    assert_released(site, worker, connections)


def test_cancel_during_read_keeps_reservation_until_read_returns(setup):
    site, worker, response, connections = setup()
    entered, release = threading.Event(), threading.Event()
    def blocked_read(size):
        entered.set()
        assert release.wait(3)
        return b'late'
    response.read = blocked_read
    client = TunnelClient('', {}, lambda *args: handle(site), lambda: {})
    socket = Socket()
    thread = threading.Thread(target=client._one, args=(socket, {'id': 'r', 'm': 'POST', 'p': '/api/generate'}))
    thread.start()
    try:
        assert entered.wait(3)
        client.cancelled.add('r')
        assert worker['inflight'] == 1
        assert connections[0].closes == 0
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()
    assert [f['t'] for f in socket.frames] == ['head']
    assert 'r' not in client.cancelled
    assert_released(site, worker, connections)


def test_preexisting_cancellation_skips_handler():
    def handler(*args):
        pytest.fail('cancelled request reached handler')
    client = TunnelClient('', {}, handler, lambda: {})
    client.cancelled.add('r')
    client._one(Socket(), {'id': 'r'})
    assert not client.cancelled


def test_handler_failure_discards_cancellation():
    client = TunnelClient('', {}, None, lambda: {})
    def handler(*args):
        client.cancelled.add('r')
        raise RuntimeError('handler failed')
    client.handler = handler
    socket = Socket()
    client._one(socket, {'id': 'r', 'm': 'POST', 'p': '/'})
    assert not client.cancelled
    assert socket.frames[-1]['msg'] == 'handler failed'


def test_later_chunk_send_failure_releases(setup):
    site, worker, response, connections = setup([b'a', b'b', b'c'])
    count = 0
    def fail_second_chunk(frame):
        nonlocal count
        if frame['t'] == 'chunk':
            count += 1
            if count == 2:
                raise RuntimeError('second chunk failed')
    owners = relay(site, Socket(callback=fail_second_chunk))
    assert owners[0].closed
    assert response.reads == 2
    assert_released(site, worker, connections)


def test_cancel_during_handler_closes_unstarted_owner(setup):
    site, worker, response, connections = setup([b'a'])
    client = TunnelClient('', {}, None, lambda: {})
    owners = []
    def handler(*args):
        result = handle(site)
        owners.append(result[2])
        client.cancelled.add('r')
        return result
    client.handler = handler
    socket = Socket()
    client._one(socket, {'id': 'r', 'm': 'POST', 'p': '/'})
    assert owners[0].closed
    assert response.reads == 0
    assert not socket.frames
    assert not client.cancelled
    assert_released(site, worker, connections)


def test_owner_close_error_still_discards_cancellation():
    client = TunnelClient('', {}, None, lambda: {})
    class Owner:
        def close(self):
            raise RuntimeError('owner close failed')
    owner = Owner()
    def handler(*args):
        client.cancelled.add('r')
        return 200, {}, owner
    client.handler = handler
    client._one(Socket(), {'id': 'r', 'm': 'POST', 'p': '/'})
    assert not client.cancelled


@pytest.mark.parametrize("failure", [None, "headers", "status"])
def test_detached_response_closed_even_before_iteration(setup, failure):
    site, worker, response, connections = setup(failure=failure)
    if failure == "status":
        response.status = 500
    status, _, owner = handle(site)
    if failure is None:
        assert status == 200
        owner.close()
        owner.close()
    else:
        assert status == 503
    assert response.closes == 1
    assert response.reads == 0
    assert_released(site, worker, connections)


def test_response_close_failure_does_not_skip_connection_cleanup(setup):
    site, worker, response, connections = setup()
    def bad_close():
        response.closes += 1
        raise RuntimeError("response close failed")
    response.close = bad_close
    _, _, owner = handle(site)
    owner.close()
    owner.close()
    assert response.closes == 1
    assert_released(site, worker, connections)
