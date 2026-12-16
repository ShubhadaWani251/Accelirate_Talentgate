"""Aadhaar OCR through Azure AI Document Intelligence, and what happens when it is not there.

RapidOCR runs inside the gunicorn worker, so every card read competes with the exam for CPU -
worst at a batch start, when fifty candidates verify at once. Moving the inference to a hosted
service is the point of this path.

What is actually worth pinning here is the DEGRADING, not the happy path. An identity gate is
the one place a dependency failure must not fail closed: a throttled, unreachable or slow
service has to mean slower local reads, never a candidate turned away from an exam they are
entitled to sit.

Document Intelligence is asynchronous - :analyze answers 202 and you poll Operation-Location -
so there are more ways for it to go wrong than there were for a single-call API, and most of
the cases below are about the poll loop rather than the submit.
"""
import base64
from unittest.mock import patch

import pytest
import requests

from api.services import aadhaar

ENDPOINT = 'https://docintel-test.cognitiveservices.azure.com'
OPERATION_URL = f'{ENDPOINT}/documentintelligence/documentModels/prebuilt-read/analyzeResults/abc'


@pytest.fixture
def azure_configured(settings):
    settings.AZURE_DOCINTEL_ENDPOINT = ENDPOINT
    settings.AZURE_DOCINTEL_KEY = 'test-key'
    settings.AZURE_DOCINTEL_TIMEOUT_SECONDS = 10
    return settings


@pytest.fixture(autouse=True)
def fake_clock():
    """Advance time only when the code sleeps, so deadlines are deterministic and tests are fast.

    Without this the timeout test would really wait ten seconds, and nobody would run it.
    """
    class Clock:
        def __init__(self):
            self.now = 1000.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    with patch.object(aadhaar.time, 'monotonic', clock.monotonic), \
         patch.object(aadhaar.time, 'sleep', clock.sleep):
        yield clock


class _Response:
    def __init__(self, status_code=200, payload=None, headers=None, raises=False):
        self.status_code = status_code
        self.headers = headers or {}
        self._payload = payload
        self._raises = raises

    def json(self):
        if self._raises:
            raise ValueError('not json')
        return self._payload


def _accepted(operation_url=OPERATION_URL):
    return _Response(202, headers={'Operation-Location': operation_url})


def _succeeded(content):
    return _Response(200, {'status': 'succeeded', 'analyzeResult': {'content': content}})


def _running():
    return _Response(200, {'status': 'running'})


class TestItIsOnlyUsedWhenConfigured:
    def test_blank_settings_keep_the_local_engine(self, settings):
        settings.AZURE_DOCINTEL_ENDPOINT = ''
        settings.AZURE_DOCINTEL_KEY = ''

        with patch.object(aadhaar, '_local_ocr_text', return_value='local text') as local, \
             patch.object(aadhaar.requests, 'post') as post:
            assert aadhaar._ocr_text(b'bytes') == 'local text'

        local.assert_called_once()
        post.assert_not_called()

    def test_an_endpoint_without_a_key_is_not_half_enabled(self, settings):
        settings.AZURE_DOCINTEL_ENDPOINT = ENDPOINT
        settings.AZURE_DOCINTEL_KEY = ''

        with patch.object(aadhaar, '_local_ocr_text', return_value='local text'), \
             patch.object(aadhaar.requests, 'post') as post:
            assert aadhaar._ocr_text(b'bytes') == 'local text'

        post.assert_not_called()


class TestTheHappyPath:
    def test_it_submits_the_image_and_returns_the_polled_text(self, azure_configured):
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()) as post, \
             patch.object(aadhaar.requests, 'get', return_value=_succeeded('2345 6789 0124')):
            assert aadhaar._ocr_text(b'card-bytes') == '2345 6789 0124'

        body = post.call_args.kwargs['json']
        assert base64.b64decode(body['base64Source']) == b'card-bytes'

    def test_it_asks_for_prebuilt_read(self, azure_configured):
        """Pins the model choice. prebuilt-idDocument costs 6.7x more, takes over twice as long,
        and returns a DocumentNumber at ~0.64 confidence where verhoeff_is_valid is decisive -
        see _DOCINTEL_MODEL's comment. A careless switch should fail here, not in production.
        """
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()) as post, \
             patch.object(aadhaar.requests, 'get', return_value=_succeeded('text')):
            aadhaar._ocr_text(b'bytes')

        url = post.call_args.args[0]
        assert 'prebuilt-read:analyze' in url
        assert 'prebuilt-idDocument' not in url
        assert f'api-version={aadhaar._DOCINTEL_API_VERSION}' in url

    def test_it_keeps_polling_while_the_analysis_is_running(self, azure_configured):
        polls = [_running(), _running(), _succeeded('eventual text')]
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', side_effect=polls) as get:
            assert aadhaar._ocr_text(b'bytes') == 'eventual text'

        assert get.call_count == 3

    def test_an_image_with_no_text_is_an_answer_not_a_failure(self, azure_configured):
        """'' means "nothing written on this card", which must NOT fall back to the local engine
        and read it a second time. Only None means the service did not answer.
        """
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=_succeeded('')), \
             patch.object(aadhaar, '_local_ocr_text') as local:
            assert aadhaar._ocr_text(b'bytes') == ''

        local.assert_not_called()


class TestItDegradesToTheLocalEngine:
    @pytest.mark.parametrize('status', [400, 401, 403, 404, 429, 500, 503])
    def test_a_submit_error_falls_back(self, azure_configured, status):
        with patch.object(aadhaar.requests, 'post', return_value=_Response(status)), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local') as local:
            assert aadhaar._ocr_text(b'bytes') == 'local'
        local.assert_called_once()

    def test_a_202_without_an_operation_location_falls_back(self, azure_configured):
        with patch.object(aadhaar.requests, 'post', return_value=_Response(202, headers={})), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

    @pytest.mark.parametrize('status', [401, 404, 429, 500])
    def test_a_poll_error_falls_back(self, azure_configured, status):
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=_Response(status)), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

    def test_a_failed_analysis_falls_back(self, azure_configured):
        failed = _Response(200, {'status': 'failed', 'error': {'code': 'InvalidImage'}})
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=failed), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

    def test_a_timeout_on_submit_falls_back(self, azure_configured):
        with patch.object(aadhaar.requests, 'post', side_effect=requests.Timeout), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

    def test_an_unreachable_service_falls_back(self, azure_configured):
        with patch.object(aadhaar.requests, 'post', side_effect=requests.ConnectionError),\
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

    def test_a_response_that_is_not_json_falls_back(self, azure_configured):
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=_Response(200, raises=True)), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

    def test_a_renamed_content_field_falls_back_rather_than_reading_blank(self, azure_configured):
        """The failure this guards is silent: succeeded, but the text is under a new key. Reading
        that as '' would mark every card unreadable while looking perfectly healthy.
        """
        renamed = _Response(200, {'status': 'succeeded', 'analyzeResult': {'text': 'hi'}})
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=renamed), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local') as local:
            assert aadhaar._ocr_text(b'bytes') == 'local'
        local.assert_called_once()


class TestTheSharedDeadline:
    def test_a_service_stuck_running_gives_up_and_falls_back(self, azure_configured):
        """The loop must end on the budget, not on a poll count, and must not spin forever."""
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=_running()) as get, \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            assert aadhaar._ocr_text(b'bytes') == 'local'

        # 10s budget at 0.3s per interval. Pinning the bound, not the exact count, because the
        # interval is a tuning constant and this test is about terminating, not about its value.
        assert 0 < get.call_count <= 1 + 10 / aadhaar._DOCINTEL_POLL_INTERVAL_SECONDS

    def test_the_whole_sequence_shares_one_budget(self, azure_configured, fake_clock):
        """Submit plus every poll, not a fresh timeout each - a merely-slow service must not run
        up an unbounded total across however many polls it takes.
        """
        started = fake_clock.now
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', return_value=_running()), \
             patch.object(aadhaar, '_local_ocr_text', return_value='local'):
            aadhaar._ocr_text(b'bytes')

        elapsed = fake_clock.now - started
        assert elapsed <= azure_configured.AZURE_DOCINTEL_TIMEOUT_SECONDS + \
            aadhaar._DOCINTEL_POLL_INTERVAL_SECONDS


class TestItNeverRaisesIntoTheIdentityRequest:
    @pytest.mark.parametrize('boom', [
        requests.Timeout, requests.ConnectionError, requests.TooManyRedirects,
        requests.RequestException,
    ])
    def test_submit_exceptions_are_contained(self, azure_configured, boom):
        with patch.object(aadhaar.requests, 'post', side_effect=boom):
            assert aadhaar._docintel_text(b'bytes') is None

    @pytest.mark.parametrize('boom', [requests.Timeout, requests.ConnectionError])
    def test_poll_exceptions_are_contained(self, azure_configured, boom):
        with patch.object(aadhaar.requests, 'post', return_value=_accepted()), \
             patch.object(aadhaar.requests, 'get', side_effect=boom):
            assert aadhaar._docintel_text(b'bytes') is None
