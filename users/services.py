from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import ApplicationDefense, Faculty, Manuscript, SubmissionReview


REVIEW_DECISIONS = {'approved', 'rejected', 'revision_required'}
PRIVILEGED_ROLES = ('is_staff', 'is_superuser', 'is_dean', 'is_headdept')


def is_privileged_user(user):
    """Return True for staff and administrative roles."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False

    return any(bool(getattr(user, role, False)) for role in PRIVILEGED_ROLES)


def get_faculty_profile(user):
    """Return the Faculty record linked to a login account, if any."""
    if not user or not getattr(user, 'is_authenticated', False):
        return None

    try:
        return user.faculty_profile
    except Faculty.DoesNotExist:
        return None


def _full_name(user):
    if not user:
        return ''

    return f'{user.first_name or ""} {user.last_name or ""}'.strip()


def _panel_faculty_ids(manuscript):
    application = manuscript.application
    if not application:
        return set()

    return {
        faculty_id
        for faculty_id in (
            application.adviser_id,
            application.panel_chair_id,
            application.panel1_id,
            application.panel2_id,
            application.panel3_id,
        )
        if faculty_id
    }


def _restricted_visibility_q(user):
    """Build the SQL filter for restricted manuscripts visible to this user."""
    query = Q(user=user)

    full_name = _full_name(user)
    if full_name:
        for field in (
            'lead_researcher',
            'co_researcher',
            'co_researcher1',
            'co_researcher2',
            'co_researcher3',
            'co_researcher4',
        ):
            query |= Q(**{f'application__{field}__iexact': full_name})

    faculty_profile = get_faculty_profile(user)
    if faculty_profile:
        query |= (
            Q(application__adviser=faculty_profile)
            | Q(application__panel_chair=faculty_profile)
            | Q(application__panel1=faculty_profile)
            | Q(application__panel2=faculty_profile)
            | Q(application__panel3=faculty_profile)
        )

    return query


def visible_manuscripts_for_user(user, queryset=None):
    """Return only repository records the user is allowed to see."""
    manuscripts = queryset if queryset is not None else Manuscript.objects.all()

    if (
        not user
        or not getattr(user, 'is_authenticated', False)
        or not getattr(user, 'is_active', False)
    ):
        return manuscripts.none()

    if is_privileged_user(user):
        return manuscripts

    return manuscripts.filter(
        Q(visibility__in=('public', 'institution'))
        | _restricted_visibility_q(user)
    )


def repository_queryset(user):
    """Approved manuscripts, optimized and filtered for the given user."""
    manuscripts = Manuscript.objects.filter(status='approved').select_related(
        'user',
        'application',
        'application__adviser',
        'application__panel_chair',
        'application__panel1',
        'application__panel2',
        'application__panel3',
    )

    return visible_manuscripts_for_user(user, manuscripts)


def search_repository(queryset, query):
    """Basic title/author/keyword/department/program search for Task 1."""
    query = (query or '').strip()
    if not query:
        return queryset

    filters = (
        Q(title__icontains=query)
        | Q(description__icontains=query)
        | Q(keywords__icontains=query)
        | Q(department__icontains=query)
        | Q(program__icontains=query)
        | Q(user__first_name__icontains=query)
        | Q(user__last_name__icontains=query)
        | Q(application__lead_researcher__icontains=query)
        | Q(application__co_researcher__icontains=query)
        | Q(application__co_researcher1__icontains=query)
        | Q(application__co_researcher2__icontains=query)
        | Q(application__co_researcher3__icontains=query)
        | Q(application__co_researcher4__icontains=query)
        | Q(application__adviser__name__icontains=query)
        | Q(application__panel_chair__name__icontains=query)
        | Q(application__panel1__name__icontains=query)
        | Q(application__panel2__name__icontains=query)
        | Q(application__panel3__name__icontains=query)
    )

    if query.isdigit():
        filters |= Q(year_completed=int(query))

    return queryset.filter(filters).distinct()


def can_view_manuscript(user, manuscript):
    """Object-level check for a manuscript that is being viewed directly."""
    if (
        not user
        or not getattr(user, 'is_authenticated', False)
        or not getattr(user, 'is_active', False)
    ):
        return False

    if is_privileged_user(user):
        return True

    # Authors can always see their own manuscript, including unpublished work.
    if manuscript.user_id == user.userID:
        return True

    if manuscript.status != 'approved':
        return False

    if manuscript.visibility in ('public', 'institution'):
        return True

    faculty_profile = get_faculty_profile(user)
    if faculty_profile and faculty_profile.facultyID in _panel_faculty_ids(manuscript):
        return True

    application = manuscript.application
    full_name = _full_name(user)
    if application and full_name:
        author_names = {
            (application.lead_researcher or '').strip().lower(),
            (application.co_researcher or '').strip().lower(),
            (application.co_researcher1 or '').strip().lower(),
            (application.co_researcher2 or '').strip().lower(),
            (application.co_researcher3 or '').strip().lower(),
            (application.co_researcher4 or '').strip().lower(),
        }
        if full_name.lower() in author_names:
            return True

    return False


def can_approve_manuscript(user, manuscript):
    """Only staff/admin or a faculty member on the linked defense may decide."""
    if (
        not user
        or not getattr(user, 'is_authenticated', False)
        or not getattr(user, 'is_active', False)
    ):
        return False

    if is_privileged_user(user):
        return True

    faculty_profile = get_faculty_profile(user)
    if not faculty_profile or not manuscript.application_id:
        return False

    return faculty_profile.facultyID in _panel_faculty_ids(manuscript)


def get_author_names(manuscript):
    """Return authors from the final defense record, with a safe fallback."""
    application = manuscript.application
    names = []

    if application:
        names = [
            application.lead_researcher,
            application.co_researcher,
            application.co_researcher1,
            application.co_researcher2,
            application.co_researcher3,
            application.co_researcher4,
        ]

    names = [name.strip() for name in names if name and name.strip()]

    if not names:
        fallback = _full_name(manuscript.user) or manuscript.user.email
        if fallback:
            names = [fallback]

    # Preserve order while removing case-insensitive duplicates.
    seen = set()
    unique_names = []
    for name in names:
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        unique_names.append(name)

    return unique_names


def get_adviser_name(manuscript):
    if manuscript.application and manuscript.application.adviser:
        return manuscript.application.adviser.name

    return None


def get_panel_member_names(manuscript):
    application = manuscript.application
    if not application:
        return []

    faculty_members = [
        application.panel_chair,
        application.panel1,
        application.panel2,
        application.panel3,
    ]

    return [member.name for member in faculty_members if member]


def find_final_defense_application(user, title):
    """Find the best final-defense record for a newly uploaded manuscript."""
    final_defenses = ApplicationDefense.objects.filter(
        user=user,
        defense_type='final',
    ).order_by('-created_at')

    clean_title = (title or '').strip()
    if clean_title:
        exact_match = final_defenses.filter(
            research_title__iexact=clean_title
        ).first()
        if exact_match:
            return exact_match

        contains_match = final_defenses.filter(
            research_title__icontains=clean_title
        ).first()
        if contains_match:
            return contains_match

    if final_defenses.count() == 1:
        return final_defenses.first()

    return None


@transaction.atomic
def record_manuscript_review(manuscript, status, actor, comments='', reviewer=None):
    """Record an approval decision and update the manuscript publication state."""
    if status not in REVIEW_DECISIONS:
        raise ValueError('Invalid review decision.')

    if reviewer is None:
        reviewer = get_faculty_profile(actor)

    content_type = ContentType.objects.get_for_model(Manuscript)
    review = SubmissionReview.objects.create(
        reviewer=reviewer,
        reviewed_by=actor,
        content_type=content_type,
        object_id=manuscript.manuscriptID,
        comments=comments or '',
        status=status,
    )

    now = timezone.now()
    manuscript.status = status

    if status == 'approved':
        manuscript.approved_at = now
        manuscript.published_at = now

        application = manuscript.application
        if application:
            if not manuscript.department:
                manuscript.department = application.department or ''
            if not manuscript.year_completed:
                manuscript.year_completed = application.created_at.year
        elif not manuscript.year_completed:
            manuscript.year_completed = manuscript.created_at.year
    else:
        manuscript.approved_at = None
        manuscript.published_at = None

    manuscript.save(update_fields=[
        'status',
        'approved_at',
        'published_at',
        'department',
        'year_completed',
    ])

    return review, manuscript
