"""Catches a candidate's Safe Exam Browser (or plain browser tab) closing mid-exam.

There is no JS event that reliably survives a process being closed or killed - `beforeunload`/
`pagehide` fire for an ordinary page refresh too, and this app explicitly supports refreshing
mid-exam (see ExamAttemptPage's cameraAcquired/fullscreenReady re-gates), so treating either as
proof of abandonment would wrongly terminate a candidate who did nothing wrong. The only signal
that actually distinguishes "closed and gone" from "reloaded and coming right back" is silence
over time: ExamAttempt.last_activity_at is stamped by CandidateAttemptAuthentication on every
authenticated request, and the exam screen pings views.exam.ExamHeartbeatView every 15 seconds
for no other purpose than to keep that stamp fresh while the browser is running. This command
watches for it going stale anyway.

The heartbeat is deliberately a request of its own. Liveness used to ride on the recording chunk
upload, the heaviest request the system makes, so a storage outage or a misconfigured CORS rule
would end the exams of candidates who were sitting there working. A liveness signal must not
depend on anything else working.

Deliberately excludes an attempt that has simply run past its own exam_duration_minutes -
finalize_expired_attempts already owns that case (scored as a normal 'submitted' outcome, not a
proctoring violation), and an attempt that is both stale AND past its deadline is exactly as
likely to be "candidate finished and walked away" as "candidate closed early", so this command
defers to the existing, less presumptive handling for that case entirely.

Not optional in any deployment that wants this signal at all - see startup.sh / crontab.example /
register-scheduled-tasks.ps1 / docker-compose.yml, all four of which schedule this alongside the
other two housekeeping commands. Safe to run concurrently from more than one process:
record_violation does its own SELECT ... FOR UPDATE before deciding anything, so two instances
racing the same row just means the second one's lock waits, re-checks under it, and finds nothing
left to do (see its own docstring) - no extra locking is needed here on top of that.

    python manage.py terminate_stale_attempts
    python manage.py terminate_stale_attempts --dry-run
    python manage.py terminate_stale_attempts --threshold-seconds 90
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from api.models import Batch, ExamAttempt
from api.services import exam_session

# Six times the client's heartbeat interval (15s - see views.exam.ExamHeartbeatView and
# authentication.HEARTBEAT_RESOLUTION, which document the three-number chain this belongs to).
# Five consecutive pings can be lost before a candidate is touched, which covers a slow network,
# a tab-switch pause, an ordinary page refresh, and a server busy with a batch start.
#
# It was 60s against a cadence this file described as "~10s" and which was really 30s - the
# recording chunk upload, the only periodic request there was. One missed chunk ended a live
# exam. The heartbeat exists so that liveness no longer depends on recording working at all.
DEFAULT_THRESHOLD_SECONDS = 90


class Command(BaseCommand):
    help = ('Terminates in-progress exam attempts whose browser/SEB has gone silent mid-exam '
            '(closed before submitting), as distinct from one that simply ran out of time.')

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run', action='store_true',
            help='Report what would be terminated without changing anything.',
        )
        parser.add_argument(
            '--threshold-seconds', type=int, default=DEFAULT_THRESHOLD_SECONDS,
            help=f'How long without any authenticated request before an attempt counts as '
                 f'stale (default {DEFAULT_THRESHOLD_SECONDS}).',
        )

    def handle(self, *args, **options):
        cutoff = timezone.now() - timedelta(seconds=options['threshold_seconds'])
        candidates = (
            ExamAttempt.objects
            .filter(
                status=ExamAttempt.Status.IN_PROGRESS,
                started_at__isnull=False,
                last_activity_at__lt=cutoff,
            )
            # A deactivated batch's attempts go quiet because the app stopped answering them -
            # authentication refuses once the batch is cancelled (see
            # CandidateAttemptAuthentication). Terminating them here would record a FAIL, and a
            # proctoring reason, against candidates whose only mistake was being in a drive
            # somebody called off. They are left in progress instead.
            .exclude(invitation__batch__status=Batch.Status.CANCELLED)
            .select_related('invitation__batch', 'candidate')
        )

        if options['dry_run']:
            stale = [a for a in candidates if not exam_session.is_expired(a)]
            for attempt in stale:
                self.stdout.write(
                    f'  attempt_id={attempt.attempt_id} '
                    f'candidate={attempt.candidate.email} '
                    f'last_activity_at={attempt.last_activity_at.isoformat()}'
                )
            self.stdout.write(self.style.WARNING(
                f'[dry run] Would terminate {len(stale)} stale attempt(s). Nothing was changed.'
            ))
            return

        terminated = 0
        for attempt in candidates:
            # Own deadline takes priority over silence - see the module docstring for why this
            # command steps aside for finalize_expired_attempts rather than double-handling it.
            if exam_session.is_expired(attempt):
                continue
            result = exam_session.record_violation(attempt, exam_session.TerminationReason.WINDOW_CLOSED)
            if result['action'] == 'terminated':
                terminated += 1

        self.stdout.write(self.style.SUCCESS(
            f'Terminated {terminated} stale attempt(s) (browser/SEB closed mid-exam).'
        ))
