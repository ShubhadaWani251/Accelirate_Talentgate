"""A deactivated batch must not let anybody sit its exam.

Deactivating a batch used to stop only the sending of NEW invites (views.batches
.BatchDeactivateView). Every link already in a candidate's inbox went on working, so a drive
that had been called off could still be sat, scored and recorded as a result.

Two enforcement points close that, and both are tested here because either one alone leaves a
hole: the token-scoped views cover a candidate who has not started yet, and
CandidateAttemptAuthentication covers one who is already mid-exam when the batch is cancelled.

What the system must NOT do is punish them. A cancelled drive is the organisation's decision;
the candidate did nothing wrong, so no attempt is terminated and no FAIL is written.
"""
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from api.models import Batch, Candidate, ExamAttempt
from api.services import exam_session
from api.services.tokens import issue_attempt_token

pytestmark = pytest.mark.django_db


@pytest.fixture
def drive(ta_user, make_batch, make_candidate, make_invitation):
    """An open batch with one invited candidate, ready to sit."""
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
    return batch, candidate, invitation


def cancel(batch):
    batch.status = Batch.Status.CANCELLED
    batch.save(update_fields=['status'])


class TestACandidateWhoHasNotStarted:
    """Every token-scoped way into the exam. One unguarded entry point is the whole hole."""

    def test_the_landing_page_reports_the_cancellation(self, api_client, drive):
        batch, _candidate, invitation = drive
        cancel(batch)

        response = api_client.get(f'/api/exam/token/{invitation.unique_link_token}/')

        assert response.status_code == 200
        assert response.data['reason'] == 'cancelled'

    def test_email_verification_is_refused(self, api_client, drive):
        batch, candidate, invitation = drive
        cancel(batch)

        response = api_client.post(
            f'/api/exam/token/{invitation.unique_link_token}/verify-email/',
            {'email': candidate.email}, format='json',
        )

        assert response.status_code == 403
        assert 'cancelled' in response.data['detail'].lower()

    def test_aadhaar_capture_is_refused(self, api_client, drive):
        batch, _candidate, invitation = drive
        cancel(batch)

        response = api_client.post(
            f'/api/exam/token/{invitation.unique_link_token}/identity/aadhaar/', {},
        )

        assert response.status_code == 403

    def test_identity_capture_is_refused(self, api_client, drive):
        batch, _candidate, invitation = drive
        cancel(batch)

        response = api_client.post(
            f'/api/exam/token/{invitation.unique_link_token}/identity/', {},
        )

        assert response.status_code == 403

    def test_the_seb_config_is_refused(self, api_client, drive):
        """Also a way in: the .seb file carries the assessment URL."""
        batch, _candidate, invitation = drive
        cancel(batch)

        response = api_client.get(
            f'/api/exam/token/{invitation.unique_link_token}/seb-config/',
        )

        assert response.status_code == 403

    def test_an_open_batch_is_untouched(self, api_client, drive):
        """The guard must not block a live drive - the obvious way to break this."""
        _batch, candidate, invitation = drive

        landing = api_client.get(f'/api/exam/token/{invitation.unique_link_token}/')
        verify = api_client.post(
            f'/api/exam/token/{invitation.unique_link_token}/verify-email/',
            {'email': candidate.email}, format='json',
        )

        assert landing.data.get('reason') != 'cancelled'
        assert verify.status_code == 200


class TestACandidateAlreadyMidExam:
    """The harder half. They hold a valid attempt token and are already inside."""

    @pytest.fixture
    def started(self, drive):
        _batch, _candidate, invitation = drive
        attempt, _ = exam_session.start_or_resume_attempt(invitation.pk, '127.0.0.1', 'pytest')
        attempt.id_verified_at = timezone.now()
        attempt.save(update_fields=['id_verified_at'])
        exam_session.begin_exam(attempt)
        return attempt

    def test_every_authenticated_call_stops(self, api_client, drive, started):
        batch, _candidate, _invitation = drive
        api_client.credentials(HTTP_AUTHORIZATION=f'Bearer {issue_attempt_token(started)}')
        assert api_client.get('/api/exam/session/').status_code == 200

        cancel(batch)

        # One check in the authentication layer covers the whole exam surface.
        assert api_client.get('/api/exam/session/').status_code == 401
        assert api_client.post('/api/exam/heartbeat/').status_code == 401
        assert api_client.post('/api/exam/submit/', {}, format='json').status_code == 401

    def test_they_are_told_the_assessment_was_cancelled(self, api_client, drive, started):
        batch, _candidate, _invitation = drive
        api_client.credentials(HTTP_AUTHORIZATION=f'Bearer {issue_attempt_token(started)}')
        cancel(batch)

        response = api_client.get('/api/exam/session/')

        body = str(response.data)
        assert 'cancelled' in body.lower(), body


class TestTheCandidateIsNotPunished:
    """A cancelled drive is the organisation's decision. Nothing about it should look, on the
    candidate's record, like something they did.
    """

    @pytest.fixture
    def started(self, drive):
        _batch, _candidate, invitation = drive
        attempt, _ = exam_session.start_or_resume_attempt(invitation.pk, '127.0.0.1', 'pytest')
        attempt.id_verified_at = timezone.now()
        attempt.save(update_fields=['id_verified_at'])
        exam_session.begin_exam(attempt)
        return attempt

    def test_blocking_does_not_terminate_the_attempt(self, api_client, drive, started):
        batch, _candidate, _invitation = drive
        api_client.credentials(HTTP_AUTHORIZATION=f'Bearer {issue_attempt_token(started)}')
        cancel(batch)

        api_client.get('/api/exam/session/')

        started.refresh_from_db()
        assert started.status == ExamAttempt.Status.IN_PROGRESS
        assert started.termination_reason in (None, '')

    def test_the_stale_sweep_leaves_them_alone(self, drive, started):
        """The consequence that would otherwise undo all of the above. Blocked attempts go
        quiet BECAUSE the app stopped answering them, so the sweep would find them silent and
        terminate every one as "browser closed" - writing a FAIL and a proctoring reason
        against candidates whose drive somebody else called off.
        """
        from api.management.commands.terminate_stale_attempts import DEFAULT_THRESHOLD_SECONDS

        batch, candidate, _invitation = drive
        cancel(batch)
        ExamAttempt.objects.filter(pk=started.pk).update(
            last_activity_at=timezone.now() - timedelta(seconds=DEFAULT_THRESHOLD_SECONDS + 60),
        )

        call_command('terminate_stale_attempts')

        started.refresh_from_db()
        candidate.refresh_from_db()
        assert started.status == ExamAttempt.Status.IN_PROGRESS
        assert candidate.result != Candidate.Result.FAIL

    def test_a_live_batch_is_still_swept(self, drive, started):
        """The sweep must keep working everywhere else - the exclusion is narrow."""
        from api.management.commands.terminate_stale_attempts import DEFAULT_THRESHOLD_SECONDS

        ExamAttempt.objects.filter(pk=started.pk).update(
            last_activity_at=timezone.now() - timedelta(seconds=DEFAULT_THRESHOLD_SECONDS + 60),
        )

        call_command('terminate_stale_attempts')

        started.refresh_from_db()
        assert started.status == ExamAttempt.Status.TERMINATED
