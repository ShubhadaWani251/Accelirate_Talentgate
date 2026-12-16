"""Create (and remove again) throwaway candidates for a load test of the exam start.

WHY THIS EXISTS. The question it answers is "can the server take N candidates starting their
exam at the same moment", and nothing else in this repository can answer it: the start of an
exam is the heaviest thing the server does per candidate - Aadhaar OCR runs synchronously in
the request (views/exam.ExamIdentityAadhaarCaptureView), a photo is uploaded to blob storage,
and gunicorn serves roughly workers x threads requests at once (gunicorn.conf.py, capped at 3
x 2). Sitting the exam afterwards is far lighter, because the proctoring guards run in the
candidate's own browser. So the spike is at the gate, and the gate is what this measures.

WHAT IT DELIBERATELY DOES NOT DO: send email. create_invitations() mints the tokens;
send_invite_and_record() is what mails them, and it is never called here. Seeding 50
candidates must not put 50 messages in anyone's inbox.

Everything it creates is named with LOAD_TEST_PREFIX and nothing else is touched, so --cleanup
is exact rather than a guess. Run it when the test is done; a batch of fake candidates left in
a real environment will turn up in somebody's dashboard counts.

    python manage.py seed_load_test --candidates 50 --out tokens.json
    python manage.py loadtest ...          (see loadtest/exam_start_load.py)
    python manage.py seed_load_test --cleanup
"""
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from api.models import Batch, BatchSection, Candidate, Invitation, Question, User
from api.services.batch_defaults import get_batch_defaults, included_sections
from api.services.invites import create_invitations

# Every row this command creates carries it, and --cleanup deletes exactly what carries it.
LOAD_TEST_PREFIX = 'LOADTEST'

# Hosts where writing throwaway rows needs no second thought. Anywhere else is somebody's real
# environment with real candidates in it, so --confirm has to be typed. Deliberately the same
# shape of guard as seed_dev_admin's, but a softer one: that command publishes a known password
# and must NEVER run remotely, while this one only writes removable rows and is useful against
# staging - which is the entire point of load testing.
LOCAL_HOSTS = {'', 'localhost', '127.0.0.1', '::1'}


class Command(BaseCommand):
    help = ('Create throwaway invited candidates for an exam-start load test, or remove them '
            'again with --cleanup. Never sends email.')

    def add_arguments(self, parser):
        parser.add_argument('--candidates', type=int, default=50,
                            help='How many candidates to create (default: 50).')
        parser.add_argument('--out', default=None,
                            help='Write the tokens to this file as JSON instead of stdout.')
        parser.add_argument('--cleanup', action='store_true',
                            help='Delete everything a previous run created, and exit.')
        parser.add_argument('--confirm', action='store_true',
                            help='Required to write to a non-local database.')

    def handle(self, *args, **options):
        self._guard_database(options['confirm'])
        if options['cleanup']:
            return self._cleanup()
        return self._seed(options['candidates'], options['out'])

    def _guard_database(self, confirmed):
        from django.db import connection
        host = (connection.settings_dict.get('HOST') or '').strip().lower()
        if host in LOCAL_HOSTS or confirmed:
            return
        raise CommandError(
            f'This would write to {host}, which is not a local database. It creates removable '
            f'rows and sends no email, but they are real rows in a real environment - re-run '
            f'with --confirm if that is what you meant, and run --cleanup afterwards.'
        )

    def _cleanup(self):
        with transaction.atomic():
            batches = Batch.objects.filter(batch_name__startswith=LOAD_TEST_PREFIX)
            batch_ids = list(batches.values_list('batch_id', flat=True))
            if not batch_ids:
                self.stdout.write('Nothing to clean up.')
                return
            # Invitations and sections cascade from the batch, but attempts and their evidence
            # are deleted explicitly first: an interrupted load test leaves attempts behind, and
            # a FK that is PROTECTed rather than CASCADEd would otherwise block the whole delete
            # with a message that does not say which row.
            candidates = Candidate.objects.filter(batch_id__in=batch_ids)
            n_candidates = candidates.count()
            n_invites = Invitation.objects.filter(batch_id__in=batch_ids).count()
            Invitation.objects.filter(batch_id__in=batch_ids).delete()
            candidates.delete()
            BatchSection.objects.filter(batch_id__in=batch_ids).delete()
            batches.delete()
        self.stdout.write(self.style.SUCCESS(
            f'Removed {len(batch_ids)} batch(es), {n_candidates} candidate(s), '
            f'{n_invites} invitation(s).'))

    def _seed(self, count, out_path):
        if count < 1:
            raise CommandError('--candidates must be at least 1.')

        owner = User.objects.select_related('role').filter(
            role__role_code='admin', is_active=True, is_deleted=False,
        ).first()
        if owner is None:
            raise CommandError('No active administrator to own the batch. Create one first.')

        defaults = get_batch_defaults()
        chosen = included_sections(defaults)
        if not chosen:
            raise CommandError(
                'No sections are selected on Configure Default Batch, so a batch created here '
                'would have nothing to assess and every exam would fail to start.'
            )

        # Checked BEFORE anything is written, because a load test against an environment with an
        # empty question bank measures the error path at speed and tells you nothing about
        # capacity. This is the single most common way to get a meaningless result.
        self._check_question_bank(chosen)

        now = timezone.now()
        stamp = now.strftime('%Y%m%d-%H%M%S')
        with transaction.atomic():
            batch = Batch.objects.create(
                batch_name=f'{LOAD_TEST_PREFIX}-{stamp}',
                college_name=f'{LOAD_TEST_PREFIX} College',
                link_valid_from=now - timedelta(minutes=5),
                link_valid_until=now + timedelta(days=1),
                status=Batch.Status.IN_PROGRESS,
                primary_ta_user=owner,
                created_by=owner,
                exam_duration_minutes=defaults['exam_duration_minutes'],
            )
            BatchSection.objects.bulk_create([
                BatchSection(batch=batch, section_id=s['section_id'],
                             question_count=s['question_count'], cutoff=s['cutoff'])
                for s in chosen
            ])
            Candidate.objects.bulk_create([
                Candidate(
                    batch=batch,
                    first_name=f'{LOAD_TEST_PREFIX}{i:04d}', last_name='Candidate',
                    # .invalid is reserved by RFC 2606 and can never be delivered, so a stray
                    # send to one of these addresses cannot reach a real person.
                    email=f'loadtest-{stamp}-{i:04d}@example.invalid',
                    aadhaar_last4=f'{i % 10000:04d}',
                    status=Candidate.Status.PENDING_INVITE,
                    validation_status=Candidate.ValidationStatus.OK,
                    created_by=owner,
                )
                for i in range(count)
            ])
            # The same call the app uses, which mints the tokens. The mailing step
            # (send_invite_and_record) is a different function and is not called.
            invitations = create_invitations(batch, owner)

        # Paired with the address, because verify-email is a gate the driver has to pass and
        # the address is not derivable from the token.
        tokens = [inv.unique_link_token for inv in invitations]
        emails = {inv.unique_link_token: inv.candidate.email for inv in invitations}
        if len(tokens) != count:
            self.stderr.write(self.style.WARNING(
                f'Asked for {count} candidates but got {len(tokens)} invitations.'))
        self._emit(batch, tokens, emails, out_path)

    def _check_question_bank(self, chosen):
        """Refuse to seed if a section cannot fill its paper.

        Counted as DISTINCT questions, for the reason the dashboard's own widget learned the
        hard way: duplicate rows inflate a plain count and report a section as ready when the
        paper cannot actually be built.
        """
        from collections import defaultdict

        from api.serializers.question import normalize_question_text

        # Exactly the dashboard widget's rule (serializers/dashboard._build_question_bank_health),
        # normalisation included, rather than a count of rows: a section holding 84 rows of 6
        # distinct questions cannot fill a 10-question paper, and a raw count calls it ready.
        distinct_by_section = defaultdict(set)
        for section_id, text in Question.objects.filter(
            status=Question.Status.ACTIVE,
        ).values_list('section_id', 'question_text'):
            distinct_by_section[section_id].add(normalize_question_text(text))

        short = []
        for section in chosen:
            have = len(distinct_by_section.get(section['section_id'], ()))
            if have < section['question_count']:
                short.append(f"{section['section_key']}: needs {section['question_count']}, "
                             f"has {have}")
        if short:
            raise CommandError(
                'The question bank cannot fill a paper, so every exam would fail to start and '
                'the test would measure the error path:\n  ' + '\n  '.join(short)
            )

    def _emit(self, batch, tokens, emails, out_path):
        import json
        payload = {'batch_id': batch.batch_id, 'batch_name': batch.batch_name,
                   'tokens': tokens, 'emails': emails}
        if out_path:
            with open(out_path, 'w', encoding='utf-8') as handle:
                json.dump(payload, handle, indent=2)
            where = out_path
        else:
            self.stdout.write(json.dumps(payload, indent=2))
            where = 'stdout'
        self.stdout.write(self.style.SUCCESS(
            f'Created {len(tokens)} invited candidate(s) in {batch.batch_name} -> {where}. '
            f'No email was sent. Run with --cleanup when the test is finished.'))
