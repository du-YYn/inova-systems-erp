"""Transporte HTTP (fases e classificação segura de falha) e assinaturas de webhook."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

import pytest

from sales.outbound_fase2 import transport as outbound_transport
from sales.outbound_fase2.signatures import (
    verify_meta_signature,
    verify_retell_signature,
    verify_standard_webhook,
)
from sales.outbound_fase2.transport import (
    StdlibHttpTransport,
    TransportError,
    classify_http_status,
    classify_transport_error,
)

SECRET_IN_QUERY = 'sl-chave-super-secreta-123'


class _FakeConn:
    """Substitui http.client.HTTPSConnection para simular falha em cada fase, sem rede."""

    fail_on = ''
    exc: Exception | None = None
    status = 200
    body = b'{"ok": true}'

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host

    def connect(self):
        if self.fail_on == 'connect':
            raise self.exc

    def request(self, method, path, body=None, headers=None):
        if self.fail_on == 'send':
            raise self.exc

    def getresponse(self):
        if self.fail_on == 'read':
            raise self.exc
        conn = self

        class _Resp:
            status = conn.status

            def read(self, n=-1):
                return conn.body

            def getheaders(self):
                return [('Content-Type', 'application/json')]

        return _Resp()

    def close(self):
        pass


def _patch_conn(monkeypatch, *, fail_on='', exc=None, status=200, body=b'{"ok": true}'):
    attrs = {'fail_on': fail_on, 'exc': exc, 'status': status, 'body': body}
    conn_cls = type('PatchedConn', (_FakeConn,), attrs)
    monkeypatch.setattr(outbound_transport.http.client, 'HTTPSConnection', conn_cls)


URL = f'https://server.example.test/api/v1/campaigns/1/leads?api_key={SECRET_IN_QUERY}'


class TestStdlibTransportPhases:
    def test_rejects_plain_http_without_connecting(self):
        with pytest.raises(TransportError) as err:
            StdlibHttpTransport().request('POST', 'http://insecure.example.test/x', json_body={})
        assert err.value.phase == 'connect'
        assert err.value.request_may_have_reached_provider is False

    def test_connect_failure_means_nothing_was_sent(self, monkeypatch):
        _patch_conn(monkeypatch, fail_on='connect', exc=ConnectionRefusedError('refused'))
        with pytest.raises(TransportError) as err:
            StdlibHttpTransport().request('POST', URL, json_body={'a': 1})
        assert err.value.phase == 'connect'
        assert err.value.kind == 'network'
        assert err.value.request_may_have_reached_provider is False

    def test_connect_timeout_is_still_safe(self, monkeypatch):
        _patch_conn(monkeypatch, fail_on='connect', exc=TimeoutError('timed out'))
        with pytest.raises(TransportError) as err:
            StdlibHttpTransport().request('POST', URL, json_body={})
        assert (err.value.phase, err.value.kind) == ('connect', 'timeout')

    def test_read_timeout_after_sending_is_uncertain(self, monkeypatch):
        _patch_conn(monkeypatch, fail_on='read', exc=TimeoutError('timed out'))
        with pytest.raises(TransportError) as err:
            StdlibHttpTransport().request('POST', URL, json_body={})
        assert (err.value.phase, err.value.kind) == ('read', 'timeout')
        assert err.value.request_may_have_reached_provider is True

    def test_error_messages_never_include_url_or_query_secret(self, monkeypatch):
        for phase in ('connect', 'send', 'read'):
            _patch_conn(monkeypatch, fail_on=phase, exc=OSError(f'boom {URL}'))
            with pytest.raises(TransportError) as err:
                StdlibHttpTransport().request('POST', URL, json_body={})
            assert SECRET_IN_QUERY not in str(err.value)
            assert 'api_key' not in str(err.value)
            assert err.value.__cause__ is None

    def test_success_returns_status_and_body(self, monkeypatch):
        _patch_conn(monkeypatch, status=201, body=b'{"call_id": "c1"}')
        resp = StdlibHttpTransport().request('POST', URL, json_body={})
        assert resp.status == 201
        assert resp.json() == {'call_id': 'c1'}

    def test_invalid_json_body_returns_none_instead_of_crashing(self, monkeypatch):
        _patch_conn(monkeypatch, status=200, body=b'<html>oops</html>')
        resp = StdlibHttpTransport().request('POST', URL, json_body={})
        assert resp.json() is None


class TestFailureClassification:
    def test_connect_phase_is_retry_safe_and_not_uncertain(self):
        failure = classify_transport_error(TransportError('connect', 'network', 'x'), idempotent=False)
        assert failure.retry_safe is True
        assert failure.uncertain is False
        assert failure.kind == 'network'

    def test_timeout_after_send_is_uncertain_and_not_retried_when_not_idempotent(self):
        failure = classify_transport_error(TransportError('read', 'timeout', 'x'), idempotent=False)
        assert failure.kind == 'timeout'
        assert failure.uncertain is True
        assert failure.retry_safe is False

    def test_timeout_after_send_is_retry_safe_only_with_idempotency(self):
        failure = classify_transport_error(TransportError('read', 'timeout', 'x'), idempotent=True)
        assert failure.uncertain is True
        assert failure.retry_safe is True

    @pytest.mark.parametrize('status,kind,retry_safe,uncertain', [
        (429, 'rate_limited', True, False),
        (503, 'unavailable', True, False),
        (408, 'timeout', True, False),
        (500, 'server_error', False, True),
        (502, 'server_error', False, True),
        (504, 'server_error', False, True),
        (401, 'auth', False, False),
        (403, 'auth', False, False),
        (400, 'invalid_request', False, False),
        (404, 'invalid_request', False, False),
        (422, 'invalid_request', False, False),
        (302, 'invalid_response', False, True),
    ])
    def test_http_status_classification_for_non_idempotent_calls(self, status, kind, retry_safe, uncertain):
        assert classify_http_status(status, idempotent=False) == (kind, retry_safe, uncertain)

    def test_server_error_is_retry_safe_when_request_is_idempotent(self):
        assert classify_http_status(500, idempotent=True) == ('server_error', True, True)


def _meta_sig(secret: str, body: bytes) -> str:
    return 'sha256=' + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class TestMetaSignature:
    BODY = b'{"entry": []}'

    def test_valid_signature(self):
        assert verify_meta_signature(self.BODY, _meta_sig('app-secret', self.BODY), 'app-secret') is True

    def test_tampered_body_is_rejected(self):
        assert verify_meta_signature(b'{"entry": [1]}', _meta_sig('app-secret', self.BODY), 'app-secret') is False

    @pytest.mark.parametrize('header', ['', 'sha256=', 'sha1=abc', 'abc', None])
    def test_missing_or_malformed_header_is_rejected(self, header):
        assert verify_meta_signature(self.BODY, header, 'app-secret') is False

    def test_missing_secret_always_rejects(self):
        assert verify_meta_signature(self.BODY, _meta_sig('', self.BODY), '') is False


def _retell_header(api_key: str, body: bytes, ts_ms: int) -> str:
    digest = hmac.new(api_key.encode(), body + str(ts_ms).encode(), hashlib.sha256).hexdigest()
    return f'v={ts_ms},d={digest}'


class TestRetellSignature:
    BODY = b'{"event": "call_ended", "call": {"call_id": "c1"}}'
    KEY = 'retell-key-123'

    def test_valid_signature_within_tolerance(self):
        now = time.time()
        header = _retell_header(self.KEY, self.BODY, int(now * 1000) - 2_000)
        assert verify_retell_signature(self.BODY, header, self.KEY, now=now) is True

    def test_tampered_body_is_rejected(self):
        now = time.time()
        header = _retell_header(self.KEY, self.BODY, int(now * 1000))
        assert verify_retell_signature(self.BODY + b' ', header, self.KEY, now=now) is False

    def test_replay_older_than_five_minutes_is_rejected(self):
        now = time.time()
        header = _retell_header(self.KEY, self.BODY, int((now - 301) * 1000))
        assert verify_retell_signature(self.BODY, header, self.KEY, now=now) is False

    def test_timestamp_far_in_the_future_is_rejected(self):
        now = time.time()
        header = _retell_header(self.KEY, self.BODY, int((now + 301) * 1000))
        assert verify_retell_signature(self.BODY, header, self.KEY, now=now) is False

    @pytest.mark.parametrize('header', ['', 'v=abc,d=def', 'd=00,v=1', None, 'v=1700000000000'])
    def test_malformed_header_is_rejected(self, header):
        assert verify_retell_signature(self.BODY, header, self.KEY, now=time.time()) is False

    def test_wrong_key_is_rejected(self):
        now = time.time()
        header = _retell_header('outra-chave', self.BODY, int(now * 1000))
        assert verify_retell_signature(self.BODY, header, self.KEY, now=now) is False

    def test_missing_key_always_rejects(self):
        now = time.time()
        header = _retell_header('', self.BODY, int(now * 1000))
        assert verify_retell_signature(self.BODY, header, '', now=now) is False


def _std_headers(secret_bytes: bytes, msg_id: str, ts: int, body: bytes, extra_sigs=()):
    signed = f'{msg_id}.{ts}.'.encode() + body
    sig = base64.b64encode(hmac.new(secret_bytes, signed, hashlib.sha256).digest()).decode()
    parts = list(extra_sigs) + [f'v1,{sig}']
    return {'webhook-id': msg_id, 'webhook-timestamp': str(ts), 'webhook-signature': ' '.join(parts)}


class TestStandardWebhooks:
    KEY = b'0123456789abcdef0123456789abcdef'
    SECRET = 'whsec_' + base64.b64encode(KEY).decode()
    BODY = b'{"event_type": "EMAIL_REPLY", "to_email": "lead@empresa.com.br"}'

    def test_valid_signature(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_1', now, self.BODY)
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is True

    def test_rotation_with_several_signatures_accepts_if_any_is_valid(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_2', now, self.BODY, extra_sigs=['v1,AAAAinvalida==', 'v1a,ignorada'])
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is True

    def test_tampered_body_is_rejected(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_3', now, self.BODY)
        assert verify_standard_webhook(self.BODY + b'x', headers, self.SECRET, now=now) is False

    def test_old_timestamp_is_rejected(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_4', now - 301, self.BODY)
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is False

    def test_future_timestamp_is_rejected(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_5', now + 301, self.BODY)
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is False

    @pytest.mark.parametrize('missing', ['webhook-id', 'webhook-timestamp', 'webhook-signature'])
    def test_missing_header_is_rejected(self, missing):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_6', now, self.BODY)
        headers.pop(missing)
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is False

    def test_non_numeric_timestamp_is_rejected(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_7', now, self.BODY)
        headers['webhook-timestamp'] = '12abc'
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is False

    def test_only_v1_scheme_is_accepted(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_8', now, self.BODY)
        headers['webhook-signature'] = headers['webhook-signature'].replace('v1,', 'v2,')
        assert verify_standard_webhook(self.BODY, headers, self.SECRET, now=now) is False

    def test_missing_or_undecodable_secret_rejects(self):
        now = int(time.time())
        headers = _std_headers(self.KEY, 'msg_9', now, self.BODY)
        assert verify_standard_webhook(self.BODY, headers, '', now=now) is False
        assert verify_standard_webhook(self.BODY, headers, 'whsec_%%%nao-base64%%%', now=now) is False
