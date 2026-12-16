from collections import defaultdict
from datetime import timedelta

from django.db.models import Case, Count, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from api.models import Batch, Candidate, ExamAttempt, Question, QuestionBankSection, User
from api.serializers.batch import annotate_batch_counts
from api.serializers.question import normalize_question_text
from api.services.access import dedupe_by_profile, visible_batches_qs, visible_candidates_qs
from api.services.batch_status_filter import filter_batches_by_status_group


def _batches_qs_for(user):
    # Every live batch, for a Staffing User and an admin alike
    # (services/access.visible_batches_qs). Routed through that one helper so the dashboard,
    # the batch list and can_access_batch can never drift apart.
    return visible_batches_qs(user)


def _build_stats(batches_qs, candidates_qs):
    # One aggregate query for the candidate-derived numbers (was 3 separate .count() calls),
    # same conditional-Count technique annotate_batch_counts already uses for batches.
    #
    # candidates_qs arrives scoped to In Progress batches and deduped by profile (see
    # build_dashboard_summary, and services/access.dedupe_by_profile) - so "Total Candidates"
    # counts real PEOPLE currently being assessed, not one count per batch appearance of the
    # same person, and not everyone who has ever been uploaded. The All Candidates page reaches
    # the identical set through ?batch_status=in_progress.
    #
    # "Completed" can't filter on Candidate.status=COMPLETED - nothing ever writes that value.
    # The exam-taking flow only ever moves Candidate.status pending_invite -> invited (see
    # serializers/candidates._effective_status's own comment); a candidate's real progress lives
    # on their latest ExamAttempt instead, exactly like the Status column on every candidate
    # list/detail view already computes it. This card was reporting 0 for exactly that reason,
    # regardless of how many candidates had actually finished. Ordered by -attempt_id, not
    # -started_at, for the same reason _latest_attempt is (see serializers/candidates.py).
    latest_attempt_status = Subquery(
        ExamAttempt.objects.filter(candidate=OuterRef('pk'))
        .order_by('-attempt_id').values('status')[:1]
    )
    # When that same latest attempt ENDED, which is the only timestamp tied to a candidate's
    # progress - Candidate.result itself records no date, so "when did this become a result" can
    # only be answered by when the attempt it came from finished.
    #
    # Coalesced across both endings because only one of them is ever written: finalize_attempt
    # sets submitted_at on a submission and terminated_at on a termination, never both. Reading
    # submitted_at alone dated a terminated candidate as null, which silently dropped every one
    # of them out of the "this week" figures.
    latest_finished_at = Subquery(
        ExamAttempt.objects.filter(candidate=OuterRef('pk'))
        .order_by('-attempt_id')
        .annotate(finished_at=Coalesce('submitted_at', 'terminated_at'))
        .values('finished_at')[:1]
    )
    # Each *_this_week figure counts what ARRIVED in the last seven days, which for a running
    # total is exactly how much higher the number is than it was a week ago. No previous-period
    # snapshot is stored anywhere, so this is derived from timestamps rather than compared
    # against history - see the frontend, which labels these "+N this week" rather than implying
    # a stored comparison it cannot make.
    #
    # active_batches is the one approximation: a batch can stop being active without leaving a
    # trace of when, so its figure counts batches CREATED active in the window. The other three
    # are exact, because a candidate, a submission and a result only ever accumulate.
    #
    # Folded into the two aggregates that already run rather than added as fresh queries: this
    # costs the dashboard no extra round trips.
    week_ago = timezone.now() - timedelta(days=7)
    # Every way an attempt can be OVER. "Finished the Test" asks whether a candidate sat it and
    # is done, not how it turned out - so a terminated attempt belongs here exactly as much as a
    # submitted one. It used to count submissions alone, which left terminated candidates
    # showing nowhere: not in this card, though they had plainly finished.
    #
    # There is no third status to add for a failure. finalize_attempt grades a submission and
    # marks every termination FAIL outright, so a failed candidate already arrives here as one
    # of these two - Fail is a RESULT (the Results Summary beside this card), never a status.
    finished_statuses = (ExamAttempt.Status.SUBMITTED, ExamAttempt.Status.TERMINATED)

    candidate_stats = candidates_qs.annotate(
        latest_attempt_status=latest_attempt_status,
        latest_finished_at=latest_finished_at,
    ).aggregate(
        total_candidates=Count('candidate_id'),
        completed=Count('candidate_id', filter=Q(latest_attempt_status__in=finished_statuses)),
        total_pass=Count('candidate_id', filter=Q(result=Candidate.Result.PASS)),
        # Fail and Borderline exist only to feed the Results Summary panel, which used to sum
        # each batch row's own pass/fail/borderline instead. Those row counts are per batch
        # MEMBERSHIP and follow the table's filter, while "Passed" above counts PEOPLE in a
        # running batch - so the panel said 11 Pass beside a card reading 4, on the same screen,
        # about the same word. Counted here, off the one queryset, the two cannot disagree.
        total_fail=Count('candidate_id', filter=Q(result=Candidate.Result.FAIL)),
        total_borderline=Count('candidate_id', filter=Q(result=Candidate.Result.BORDERLINE)),
        total_candidates_this_week=Count('candidate_id', filter=Q(created_at__gte=week_ago)),
        completed_this_week=Count('candidate_id', filter=Q(
            latest_attempt_status__in=finished_statuses,
            latest_finished_at__gte=week_ago)),
        total_pass_this_week=Count('candidate_id', filter=Q(
            result=Candidate.Result.PASS, latest_finished_at__gte=week_ago)),
    )
    batch_stats = batches_qs.aggregate(
        active_batches=Count('batch_id', filter=Q(status=Batch.Status.IN_PROGRESS)),
        active_batches_this_week=Count('batch_id', filter=Q(
            status=Batch.Status.IN_PROGRESS, created_at__gte=week_ago)),
    )
    return {**batch_stats, **candidate_stats}


def _build_batches_overview(batches_qs, status_group='active'):
    # Filtered by the unified Batch Status control - 'active' (In Progress) by default, so a
    # finished drive, an unfinished Draft upload or a deactivated batch don't sit in the normal
    # view alongside the work still being done. All three remain fully visible by switching the
    # filter (see filter_batches_by_status_group) - nothing here is hidden outright, only
    # excluded from the default view.
    #
    # Ordered by how much attention a batch still wants, then newest-first within each band.
    # The default view is one status now, so this orders nothing within it; it still matters
    # under 'all', where sorting by date alone interleaves finished batches with live ones and
    # scatters the rows a TA can still act on down a list they have to read all of.
    #
    #   0  in progress (and drafts, in the groups that include them) - live work
    #   1  completed   - done, kept for reference
    #   2  cancelled   - not work at all, even though it is shown
    qs = annotate_batch_counts(
        filter_batches_by_status_group(batches_qs, status_group)
        .select_related('primary_ta_user')
        .annotate(status_rank=Case(
            When(status=Batch.Status.COMPLETED, then=Value(1)),
            When(status=Batch.Status.CANCELLED, then=Value(2)),
            default=Value(0), output_field=IntegerField(),
        ))
        .order_by('status_rank', '-created_at')
    )
    rows = []
    for batch in qs:
        row = {
            'batch_id': batch.batch_id,
            'batch_name': batch.batch_name,
            'college_name': batch.college_name,
            'total_candidates': batch.total_candidates,
            'status': batch.status,
            'status_display': batch.get_status_display(),
            'pass_count': batch.pass_count,
            'fail_count': batch.fail_count,
            'borderline_count': batch.borderline_count,
            # Sent to Staffing Users as well as admins, since they now see every batch rather
            # than only their own (services/access.visible_batches_qs). Whose batch a row is
            # stops being implicit the moment the list stops being personal - without this the
            # Owner column the dashboard draws would be a column of blanks. select_related
            # above keeps it one query rather than one per row.
            'primary_ta_user_name': batch.primary_ta_user.full_name,
        }
        rows.append(row)
    return rows


def _build_question_bank_health():
    """Per-section readiness, counted by DISTINCT question rather than by row.

    Counting rows made this widget report OK while a section held 84 rows of only 6 distinct
    questions - an exam drawing 10 per section couldn't be built, yet the dashboard was green.
    Duplicates are now blocked at entry, but existing ones still inflate the raw count, and a
    health check that can't be trusted is worse than no health check.
    """
    active = (
        Question.objects
        .filter(status=Question.Status.ACTIVE)
        .values_list('section_id', 'question_text')
    )
    distinct_by_section = defaultdict(set)
    for section_id, text in active:
        distinct_by_section[section_id].add(normalize_question_text(text))

    result = []
    # Active only, same reasoning as the question template (services/question_bank.py): this
    # panel exists to tell an admin which sections still need questions before a batch can run
    # them. A retired section cannot be run at all, so reporting it as short of its minimum is
    # an alarm about work that would be wasted.
    for section in QuestionBankSection.objects.filter(is_active=True):
        unique_count = len(distinct_by_section.get(section.section_id, ()))
        result.append({
            'section_name': section.section_name,
            'active_count': unique_count,
            'min_required_active': section.min_required_active,
            'is_ok': unique_count >= section.min_required_active,
        })
    return result


def _build_ta_accounts():
    return [
        {
            'user_id': u.user_id,
            'full_name': u.full_name,
            'role_name': u.role.role_name,
            'is_active': u.is_active,
        }
        for u in User.objects.filter(is_deleted=False).select_related('role').order_by('first_name')
    ]


def build_dashboard_summary(user, batch_status='active'):
    """Shapes the /api/dashboard/ response: stat cards + batches overview for every caller,
    plus question-bank-health and TA-account summaries for admins only.

    `batch_status` (the dashboard's unified Batch Status filter -
    active/completed/draft/cancelled/all) only scopes the batches_overview table, not the stat
    cards above it: "Active Batches", "Total Candidates" etc. describe the org's overall state
    and shouldn't change just because the reviewer is looking at the Draft or Cancelled list
    underneath. The Results Summary panel beside those cards is fed from `stats` for the same
    reason - it reads as one of them, so it has to be scoped like one of them.
    """
    is_admin = user.role.role_code == 'admin'
    batches_qs = _batches_qs_for(user)
    # Every stat card describes the work CURRENTLY RUNNING: candidates sitting in a batch whose
    # status is In Progress. "Active Batches" always meant that; the other three now agree with
    # it, so the row reads as one thought rather than one live number beside three all-time ones.
    #
    # Filtered BEFORE dedupe_by_profile, which is load-bearing. Dedupe keeps each person's most
    # recently created batch membership; deduping first would drop someone whose newest
    # membership is in a finished batch even though they are also sitting in a running one, and
    # they would vanish from a count of who is being assessed right now.
    #
    # Each card links to the All Candidates list carrying this same scope as `batch_status`
    # (see views/candidates.CandidateListView), so clicking a number lands on the rows it counts.
    candidates_qs = dedupe_by_profile(
        visible_candidates_qs(user).filter(batch__status=Batch.Status.IN_PROGRESS)
    )

    response = {
        'stats': _build_stats(batches_qs, candidates_qs),
        'batches_overview': _build_batches_overview(batches_qs, batch_status),
        'batch_status_group': (batch_status or 'active').strip().lower(),
    }
    if is_admin:
        response['question_bank_health'] = _build_question_bank_health()
        response['ta_accounts'] = _build_ta_accounts()
    return response
