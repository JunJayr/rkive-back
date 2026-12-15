from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import ApplicationDefense, AuditLog, Faculty, Manuscript, PanelApplication, SubmissionReview


REVIEW_DECISIONS = {'approved', 'rejected', 'revision_required'}
PRIVILEGED_ROLES = ('is_staff', 'is_superuser')
# Supported account roles (exactly five). "Faculty" is an academic descriptor
# and a legacy alias, never a selectable account role. "Dean" is a final
# approver role (legacy is_dean flag remains supported for existing records).
# The former separate Superadmin role was consolidated into Admin: legacy
# 'superadmin' values normalize to 'admin' and the literal role can no
# longer be granted. Admin has system-management authority only and never
# academic approval authority.
ACCOUNT_TYPES = ('student', 'panel', 'department_head', 'dean', 'admin')
ACCOUNT_TYPE_LABELS = {
    'student': 'Student',
    'panel': 'Panel / Adviser',
    'department_head': 'Department Head',
    'dean': 'Dean',
    'admin': 'Admin',
}
LEGACY_ACCOUNT_ALIASES = {
    'faculty': 'panel',
    'panelist': 'panel',
    'adviser': 'panel',
    'user': 'student',
    'headdept': 'department_head',
    'head_department': 'department_head',
    'superadmin': 'admin',
    'super_admin': 'admin',
    'root': 'admin',
}


def _is_active_user(user):
    return bool(
        user
        and getattr(user, 'is_authenticated', False)
        and getattr(user, 'is_active', False)
    )


def is_admin(user):
    """Consolidated Admin role: system management only, no academic approvals.

    Covers canonical admin accounts plus legacy staff/superuser flags so
    pre-consolidation system administrators keep working as Admin.
    """
    if not _is_active_user(user):
        return False
    if normalize_account_type(getattr(user, 'account_type', '')) == 'admin':
        return True
    return bool(getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False))


def is_superadmin(user):
    """Removed role: Superadmin no longer exists operationally.

    Retained as a fail-closed stub so any missed reference grants nothing.
    Use is_admin() for system administration; academic approval paths must
    never consult this helper.
    """
    return False


def is_research_admin(user):
    """Legacy name for the consolidated Admin system-management role."""
    return is_admin(user)


def can_administer_academics(user):
    """Academic operations monitoring/metadata by Admin (never approvals)."""
    return is_admin(user)


def can_manage_system(user):
    """System/security/privileged-account control by Admin."""
    return is_admin(user)


def is_privileged_user(user):
    """Back-compat helper: any administrative/system role."""
    if not user or not getattr(user, 'is_authenticated', False):
        return False
    return bool(getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False))


def normalize_account_type(value):
    """Return one of the five canonical roles; legacy names are accepted."""
    value = (value or '').strip().lower().replace('-', '_').replace(' ', '_')
    if value in LEGACY_ACCOUNT_ALIASES:
        return LEGACY_ACCOUNT_ALIASES[value]
    if value == 'panel_adviser' or value == 'panel___adviser':
        return 'panel'
    return value if value in ACCOUNT_TYPES else ''


def is_dean(user):
    """Final academic approver for defense applications.

    Canonical resolution only: get_account_type() already honours the
    legacy is_dean flag for pre-canonical accounts, while ensuring a
    consolidated Admin (including legacy superuser accounts that carry
    stale is_dean flags) can never pass as Dean.
    """
    if not _is_active_user(user):
        return False
    return get_account_type(user) == 'dean'


def get_account_type(user):
    """Canonical role with system > department > dean > panel > student precedence.

    A non-stored/default legacy account keeps working from its boolean flags.
    Explicit canonical values other than ``student`` always win so an audited
    role assignment is never silently overridden by a stale alias.
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return None
    stored = normalize_account_type(getattr(user, 'account_type', ''))
    if stored and stored != 'student':
        return stored
    if bool(getattr(user, 'is_superuser', False)):
        # Legacy superusers were consolidated into the Admin role.
        return 'admin'
    if bool(getattr(user, 'is_staff', False)):
        return 'admin'
    if bool(getattr(user, 'is_department_head', False) or getattr(user, 'is_headdept', False)):
        return 'department_head'
    if bool(getattr(user, 'is_dean', False)):
        return 'dean'
    if bool(getattr(user, 'is_faculty', False)):
        return 'panel'
    return 'student'


def can_manage_accounts(user):
    return is_admin(user) or bool(
        _is_active_user(user)
        and (getattr(user, 'is_department_head', False) or getattr(user, 'is_headdept', False))
    )


def can_import_accounts(user):
    """Bulk account imports are an Admin system-management function."""
    return is_admin(user)


def log_audit(actor, action, target=None, summary='', metadata=None, request=None):
    """Record an administrative/security event."""
    try:
        target_type = ''
        target_id = ''
        if target is not None:
            target_type = f'{target._meta.app_label}.{target._meta.model_name}'
            pk = getattr(target, 'pk', None)
            target_id = '' if pk is None else str(pk)
        ip_address = None
        if request is not None:
            xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').split(',')[0].strip()
            ip_address = xff or request.META.get('REMOTE_ADDR') or None
        return AuditLog.objects.create(
            actor=actor if getattr(actor, 'is_authenticated', False) else None,
            action=(action or '')[:120],
            target_type=target_type[:120],
            target_id=target_id[:64],
            summary=summary or '',
            metadata=metadata or {},
            ip_address=ip_address,
        )
    except Exception:
        # Audit logging must never break the main request path.
        return None


def get_faculty_profile(user):
    """Return the Faculty record linked to a login account, if any."""
    if not user or not getattr(user, 'is_authenticated', False):
        return None

    try:
        return user.faculty_profile
    except Faculty.DoesNotExist:
        return None


def ensure_faculty_profile(user):
    """Link a Panel / Adviser account to a Faculty record for nomination rosters.

    Panel nominations and defense rosters select from ``Faculty`` records, so a
    panel account without one is invisible to those workflows. Linked records
    keep stable identity by ``Faculty.user`` and sync display name/department
    from the user account.
    """
    if not user or get_account_type(user) != 'panel':
        return None

    department = (getattr(user, 'department', '') or '').strip() or None
    base_name = f'{getattr(user, "first_name", "") or ""} {getattr(user, "last_name", "") or ""}'.strip()
    base_name = base_name or (getattr(user, 'email', '') or 'Panel Adviser')
    existing = Faculty.objects.filter(user=user).first()
    if existing:
        updated = []
        desired_name = base_name
        if desired_name and (existing.name or '').strip().casefold() != desired_name.casefold():
            conflict = Faculty.objects.filter(name__iexact=desired_name).exclude(facultyID=existing.facultyID).first()
            if not conflict:
                existing.name = desired_name
                updated.append('name')
        if not (existing.department or '').strip() and department:
            existing.department = department
            updated.append('department')
        if department and (existing.department or '').strip().casefold() != department.casefold():
            # Keep faculty record aligned with the linked account's department.
            existing.department = department
            if 'department' not in updated:
                updated.append('department')
        if updated:
            existing.save(update_fields=updated)
        return existing

    name = base_name
    suffix = 2
    while Faculty.objects.filter(name__iexact=name).exists():
        name = f'{base_name} ({suffix})'
        suffix += 1

    return Faculty.objects.create(
        name=name,
        department=department,
        user=user,
    )


def _full_name(user):
    if not user:
        return ''

    return f'{user.first_name or ""} {user.last_name or ""}'.strip()


def _application_faculty_ids(obj):
    """Faculty IDs assigned to a PanelApplication or ApplicationDefense."""
    return {
        fid for fid in (
            getattr(obj, 'adviser_id', None),
            getattr(obj, 'panel_chair_id', None),
            getattr(obj, 'panel1_id', None),
            getattr(obj, 'panel2_id', None),
            getattr(obj, 'panel3_id', None),
        ) if fid
    }


def get_application_committee_chair_id(obj):
    return getattr(obj, 'panel_chair_id', None)


def is_committee_chair_for(user, obj):
    faculty = get_faculty_profile(user)
    chair_id = get_application_committee_chair_id(obj)
    return bool(faculty and chair_id and faculty.facultyID == chair_id)


def can_review_application(user, obj, allow_exceptional=False):
    """Only assigned faculty may record academic reviews.

    Admin (including legacy superuser accounts) has no academic decision
    authority; exceptional interventions go through the separate audited
    admin-intervention operation and never substitute for an approval.
    """
    if not _is_active_user(user):
        return False
    if is_admin(user):
        return False
    faculty = get_faculty_profile(user)
    if not faculty:
        return False
    return faculty.facultyID in _application_faculty_ids(obj)


def get_faculty_queue(user):
    """Nomination/defense applications and manuscripts assigned to the current faculty user.

    Faculty see assignments; Admin/Superadmin may monitor all operations.
    """
    faculty = get_faculty_profile(user)
    can_monitor = can_administer_academics(user)
    if not faculty and not can_monitor:
        return {
            'panel_nominations': [], 'concept_defenses': [], 'proposal_defenses': [],
            'final_defenses': [], 'other_defenses': [], 'manuscripts_for_review': [],
        }

    q = Q()
    mq = Q()
    if faculty:
        q = (
            Q(adviser=faculty) | Q(panel_chair=faculty) |
            Q(panel1=faculty) | Q(panel2=faculty) | Q(panel3=faculty)
        )
        mq = (
            Q(application__adviser=faculty) | Q(application__panel_chair=faculty) |
            Q(application__panel1=faculty) | Q(application__panel2=faculty) | Q(application__panel3=faculty)
        )

    def serialize_panel(p):
        ct = ContentType.objects.get_for_model(p)
        latest = SubmissionReview.objects.filter(content_type=ct, object_id=p.panelID).order_by('-reviewed_at', '-reviewID').first()
        return {
            'type': 'panel_nomination',
            'id': p.panelID,
            'research_title': p.research_title,
            'lead_researcher': p.lead_researcher,
            'adviser': p.adviser.name if p.adviser else None,
            'created_at': p.created_at.isoformat() if p.created_at else None,
            'latest_status': latest.status if latest else 'pending',
            'latest_comments': latest.comments if latest else '',
            'is_committee_chair': is_committee_chair_for(user, p),
            'can_review': can_review_application(user, p),
        }

    def serialize_defense(d, dtype):
        ct = ContentType.objects.get_for_model(d)
        latest = SubmissionReview.objects.filter(content_type=ct, object_id=d.applicationID).order_by('-reviewed_at', '-reviewID').first()
        return {
            'type': dtype,
            'id': d.applicationID,
            'research_title': d.research_title,
            'lead_researcher': d.lead_researcher,
            'department': d.department,
            'adviser': d.adviser.name if d.adviser else None,
            'datetime_defense': d.datetime_defense,
            'created_at': d.created_at.isoformat() if d.created_at else None,
            'latest_status': latest.status if latest else 'pending',
            'latest_comments': latest.comments if latest else '',
            'is_committee_chair': is_committee_chair_for(user, d),
            'can_review': can_review_application(user, d),
        }

    def serialize_manuscript(m):
        return {
            'type': 'manuscript',
            'id': m.manuscriptID,
            'manuscriptID': m.manuscriptID,
            'title': m.title,
            'authors': get_author_names(m),
            'department': m.department,
            'adviser': get_adviser_name(m),
            'created_at': m.created_at.isoformat() if m.created_at else None,
            'latest_status': m.status or 'pending',
            'latest_comments': '',
            'can_review': can_approve_manuscript(user, m),
        }

    if can_monitor:
        panels = PanelApplication.objects.select_related('adviser', 'panel_chair').all().order_by('-created_at')
        defenses = ApplicationDefense.objects.select_related('adviser', 'panel_chair').all().order_by('-created_at')
        manuscripts = Manuscript.objects.select_related(
            'user', 'application', 'application__adviser',
            'application__panel_chair', 'application__panel1',
            'application__panel2', 'application__panel3',
        ).all().order_by('-created_at')
    else:
        panels = PanelApplication.objects.select_related('adviser', 'panel_chair').filter(q).order_by('-created_at')
        defenses = ApplicationDefense.objects.select_related('adviser', 'panel_chair').filter(q).order_by('-created_at')
        manuscripts = Manuscript.objects.select_related(
            'user', 'application', 'application__adviser',
            'application__panel_chair', 'application__panel1',
            'application__panel2', 'application__panel3',
        ).filter(mq).order_by('-created_at')

    return {
        'panel_nominations': [serialize_panel(p) for p in panels[:100]],
        'concept_defenses': [serialize_defense(d, 'concept_defense') for d in defenses if (d.defense_type or '') == 'concept'][:100],
        'proposal_defenses': [serialize_defense(d, 'proposal_defense') for d in defenses if (d.defense_type or '') == 'proposal'][:100],
        'final_defenses': [serialize_defense(d, 'final_defense') for d in defenses if (d.defense_type or '') == 'final'][:100],
        'other_defenses': [serialize_defense(d, 'defense_application') for d in defenses if not d.defense_type][:100],
        'manuscripts_for_review': [serialize_manuscript(m) for m in manuscripts[:100]],
    }


def get_application_reviews(obj):
    ct = ContentType.objects.get_for_model(obj)
    obj_id = getattr(obj, 'panelID', None) or getattr(obj, 'applicationID')
    return SubmissionReview.objects.filter(content_type=ct, object_id=obj_id).select_related('reviewer', 'reviewed_by').order_by('-reviewed_at', '-reviewID')


def committee_review_completeness(obj):
    """Advisory check for committee chair coordination (does not hard-block)."""
    reviews = list(get_application_reviews(obj))
    assigned = _application_faculty_ids(obj)
    reviewers = {r.reviewer_id for r in reviews if r.reviewer_id}
    decided = [r for r in reviews if (r.status or '') in REVIEW_DECISIONS]
    return {
        'assigned_faculty_count': len(assigned),
        'reviewer_faculty_count': len(reviewers & assigned),
        'decision_count': len(decided),
        'has_any_decision': bool(decided),
        'all_assigned_reviewed': bool(assigned) and assigned.issubset(reviewers),
    }


@transaction.atomic
def record_application_review(obj, status, actor, comments='', committee_decision=False):
    """Record a review decision for a PanelApplication/ApplicationDefense."""
    if status not in REVIEW_DECISIONS:
        raise ValueError('Invalid review decision.')
    reviewer = get_faculty_profile(actor)
    ct = ContentType.objects.get_for_model(obj)
    obj_id = getattr(obj, 'panelID', None) or getattr(obj, 'applicationID')
    review = SubmissionReview.objects.create(
        reviewer=reviewer,
        reviewed_by=actor,
        content_type=ct,
        object_id=obj_id,
        comments=comments or '',
        status=status,
    )
    # committee_decision flag is carried by callers/audit metadata; SubmissionReview
    # remains the canonical decision record for compatibility.
    return review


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
        | Q(category__icontains=query)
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


def _author_filter(value):
    value = (value or '').strip()
    if not value:
        return Q()
    return (
        Q(user__first_name__icontains=value)
        | Q(user__last_name__icontains=value)
        | Q(user__email__icontains=value)
        | Q(application__lead_researcher__icontains=value)
        | Q(application__co_researcher__icontains=value)
        | Q(application__co_researcher1__icontains=value)
        | Q(application__co_researcher2__icontains=value)
        | Q(application__co_researcher3__icontains=value)
        | Q(application__co_researcher4__icontains=value)
    )


def apply_repository_filters(queryset, params):
    """Apply structured filters (Task 5). `params` is a querydict-like mapping."""
    q = (params.get('q') or '').strip()
    if q:
        queryset = search_repository(queryset, q)

    department = (params.get('department') or '').strip()
    if department:
        queryset = queryset.filter(department__icontains=department)

    program = (params.get('program') or '').strip()
    if program:
        queryset = queryset.filter(program__icontains=program)

    year = (params.get('year') or params.get('year_completed') or '').strip()
    if year.isdigit():
        queryset = queryset.filter(year_completed=int(year))

    keyword = (params.get('keyword') or '').strip()
    if keyword:
        queryset = queryset.filter(keywords__icontains=keyword)

    category = (params.get('category') or '').strip()
    if category:
        queryset = queryset.filter(category__icontains=category)

    author = (params.get('author') or '').strip()
    if author:
        queryset = queryset.filter(_author_filter(author)).distinct()

    return queryset.distinct()


def apply_repository_sort(queryset, sort):
    sort = (sort or 'newest').strip().lower()
    mapping = {
        'newest': ('-published_at', '-created_at'),
        'oldest': ('published_at', 'created_at'),
        'title': ('title', '-created_at'),
        'title_desc': ('-title', '-created_at'),
        'year_desc': ('-year_completed', '-created_at'),
        'year_asc': ('year_completed', '-created_at'),
        'most_viewed': ('-view_count', '-published_at', '-created_at'),
        'most_downloaded': ('-download_count', '-published_at', '-created_at'),
    }
    return queryset.order_by(*mapping.get(sort, mapping['newest']))


def paginate_queryset(queryset, page, page_size, default_size=12, max_size=50):
    try:
        page = max(int(page or 1), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(page_size or default_size)
    except (TypeError, ValueError):
        page_size = default_size
    page_size = min(max(page_size, 1), max_size)

    total = queryset.count()
    start = (page - 1) * page_size
    end = start + page_size
    items = list(queryset[start:end])
    total_pages = (total + page_size - 1) // page_size if page_size else 1
    return items, {
        'count': total,
        'page': page,
        'page_size': page_size,
        'total_pages': total_pages,
        'has_next': page < total_pages,
        'has_previous': page > 1,
    }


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


def can_approve_manuscript(user, manuscript, allow_exceptional=False):
    """Manuscript publication decisions: assigned faculty, or Admin acting
    in its research-repository administration capacity (publication of an
    already Dean-approved, cleared manuscript). This never applies to
    defense-workflow approvals, which Admin cannot perform."""
    if not _is_active_user(user):
        return False

    if is_admin(user):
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


def _split_keywords(value):
    return [k.strip().lower() for k in (value or '').split(',') if k.strip()]


def get_related_manuscripts(user, manuscript, limit=5):
    """Approved, visible manuscripts related by keywords/department/topic."""
    base = repository_queryset(user).exclude(manuscriptID=manuscript.manuscriptID)

    keywords = _split_keywords(manuscript.keywords)
    q = Q()
    for kw in keywords[:8]:
        q |= Q(keywords__icontains=kw)

    dept = (manuscript.department or '').strip()
    if dept:
        q |= Q(department__iexact=dept)

    # Light topic match from title words (ignore very short/common tokens).
    for token in [t for t in (manuscript.title or '').split() if len(t) >= 4][:5]:
        q |= Q(title__icontains=token)

    if q:
        related = list(base.filter(q).distinct().order_by('-published_at', '-created_at')[:limit])
    else:
        related = []

    if len(related) < limit and dept:
        seen = {m.manuscriptID for m in related}
        extra = base.filter(department__iexact=dept).exclude(manuscriptID__in=seen).order_by('-published_at', '-created_at')[: limit - len(related)]
        related.extend(list(extra))

    if len(related) < limit:
        seen = {m.manuscriptID for m in related}
        extra = base.exclude(manuscriptID__in=seen).order_by('-published_at', '-created_at')[: limit - len(related)]
        related.extend(list(extra))

    return related[:limit]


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
