"""Liveness: the candidate says "still here", and the sweep believes them.

The bug this guards against ended real exams in production. terminate_stale_attempts decides a
candidate has gone when ExamAttempt.last_activity_at goes quiet, and nothing in the exam screen
called the server on a timer except the recording chunk upload - so liveness rode on a
multi-megabyte video POST. When those uploads slowed or failed, candidates who were sitting
there working were terminated and told their browser had closed.

Two things are therefore tested here: that the heartbeat works, and that the three numbers it
depends on stay in a relationship that makes sense. The second is the more valuable, because the
original failure was not a broken line of code - it was three constants that each looked
reasonable alone and no longer agreed with each other.
"""
from datetime import timedelta

import pytest
from django.utils import timezone

from django.core.management import call_command

from api.authentication import HEARTBEAT_RESOLUTION
from api.management.commands.terminate_stale_attempts import DEFAULT_THRESHOLD_SECONDS
from api.models import ExamAttempt
from api.services import exam_session
from api.services.tokens import issue_attempt_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def attempt(ta_user, make_batch, make_candidate, make_invitation):
    """An attempt that has begun, built the same way test_exam_link_reuse builds one.

    Zero questions per section: nothing here exercises the paper, and stocking the bank for a
    test about a timestamp would only make it slower and more fragile.
    """
    batch = make_batch(
        ta_user, link_valid_from=timezone.now() - timedelta(minutes=10),
        link_valid_until=timezone.now() + timedelta(days=2),
        logical_questions=0, quantitative_questions=0,
        verbal_questions=0, programming_questions=0,
    )
    candidate = make_candidate(batch, ta_user)
    invitation = make_invitation(
        candidate, ta_user, link_expired_at=timezone.now() + timedelta(days=3),
    )
    started, _ = exam_session.start_or_resume_attempt(invitation.pk, '127.0.0.1', 'pytest')
    started.id_verified_at = timezone.now()
    started.save(update_fields=['id_verified_at'])
    exam_session.begin_exam(started)
    return started


@pytest.fixture
def attempt_client(api_client, attempt):
    """api_client carrying the attempt's own JWT - the exam portal authenticates as the
    ATTEMPT, not as a User (see authentication.CandidateAttemptAuthentication)."""
    api_client.credentials(HTTP_AUTHORIZATION=f'Bearer {issue_attempt_token(attempt)}')
    return api_client


class TestTheNumbersAgree:
    """No request is made here on purpose. These are the relationships that were broken.

    Each constant looked defensible in isolation: a 20s write throttle, a 60s silence threshold,
    a 30s recording chunk. Written down together, the margin was one missed upload.
    """

    def test_every_ping_writes_the_stamp(self, settings):
        """The throttle must be below the ping interval, or pings are silently discarded.

        At a 15s ping and a 20s throttle - the values before this change - every other ping
        wrote nothing, so the stamp really moved every 30s, not 15s.
        """
        interval = timedelta(seconds=settings.EXAM_HEARTBEAT_INTERVAL_SECONDS)
        assert HEARTBEAT_RESOLUTION < interval, (
            f'the write throttle ({HEARTBEAT_RESOLUTION}) is not below the ping interval '
            f'({interval}), so some pings will not refresh last_activity_at'
        )

    def test_a_candidate_survives_several_missed_pings(self, settings):
        """One missed ping must never be fatal. A flaky connection, a page reload, or a server
        busy with a batch start can all swallow one, and none of them means the candidate left.
        """
        interval = settings.EXAM_HEARTBEAT_INTERVAL_SECONDS
        assert DEFAULT_THRESHOLD_SECONDS >= interval * 4, (
            f'the sweep threshold ({DEFAULT_THRESHOLD_SECONDS}s) tolerates fewer than four '
            f'missed pings at a {interval}s interval'
        )


class TestTheHeartbeatKeepsAnAttemptAlive:
    def test_it_refreshes_last_activity(self, attempt_client, attempt):
        ExamAttempt.objects.filter(pk=attempt.pk).update(
            last_activity_at=timezone.now() - timedelta(minutes=10),
        )

        response = attempt_client.post('/api/exam/heartbeat/')

        assert response.status_code == 200
        attempt.refresh_from_db()
        assert timezone.now() - attempt.last_activity_at < timedelta(seconds=5)

    def test_it_reports_the_attempt_status(self, attempt_client, attempt):
        """So a client whose attempt was closed from under it - by the sweep, the deadline, or a
        proctoring termination in another tab - finds out from the cheapest call it makes.
        """
        response = attempt_client.post('/api/exam/heartbeat/')
        assert response.data['status'] == attempt.status

    def test_it_refuses_an_unauthenticated_caller(self, api_client):
        assert api_client.post('/api/exam/heartbeat/').status_code == 401


class TestTheSweepRespectsIt:
    def test_a_beating_attempt_is_left_alone(self, attempt_client, attempt):
        """The whole point: an attempt that is only sending heartbeats - no recording, no
        answers - must survive. Recording is exactly what used to be load-bearing here.
        """
        ExamAttempt.objects.filter(pk=attempt.pk).update(
            last_activity_at=timezone.now() - timedelta(seconds=DEFAULT_THRESHOLD_SECONDS + 30),
        )
        attempt_client.post('/api/exam/heartbeat/')

        call_command('terminate_stale_attempts')

        attempt.refresh_from_db()
        assert attempt.status == ExamAttempt.Status.IN_PROGRESS

    def test_a_silent_attempt_is_still_terminated(self, attempt):
        """The sweep must keep doing its job - a browser that really did close should not hold
        an attempt open forever.
        """
        ExamAttempt.objects.filter(pk=attempt.pk).update(
            last_activity_at=timezone.now() - timedelta(seconds=DEFAULT_THRESHOLD_SECONDS + 30),
        )

        call_command('terminate_stale_attempts')

        attempt.refresh_from_db()
        assert attempt.status == ExamAttempt.Status.TERMINATED
