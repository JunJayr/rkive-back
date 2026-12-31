from django.db import models
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from .managers import UserAccountManager
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType

class UserAccount(AbstractBaseUser, PermissionsMixin):
    """Login account with one of RKIVE's supported account roles.

    The legacy boolean flags are retained so existing records and approval
    history remain valid. `account_type` is the canonical role and is derived
    from those flags by migrations (legacy data may predate newer roles).
    """

    # Exactly five canonical roles. The former Superadmin role was
    # consolidated into Admin (see migration 0014); 'superadmin' values in
    # legacy rows normalize to 'admin' in services.normalize_account_type.
    ROLE_CHOICES = [
        ('student', 'Student'),
        ('panel', 'Panel / Adviser'),
        ('department_head', 'Department Head'),
        ('dean', 'Dean'),
        ('admin', 'Admin'),
    ]

    userID = models.AutoField(primary_key=True)
    email = models.EmailField(unique=True, max_length=255)
    password = models.CharField(max_length=255)
    first_name = models.CharField(max_length=255)
    last_name = models.CharField(max_length=255)

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    is_superuser = models.BooleanField(default=False)
    is_dean = models.BooleanField(default=False)
    is_headdept = models.BooleanField(default=False)
    is_faculty = models.BooleanField(default=False)
    is_student = models.BooleanField(default=True)
    # Department-level administration. `is_headdept` is retained as a legacy
    # alias; `is_department_head` is the canonical flag used by the workflow.
    is_department_head = models.BooleanField(default=False)
    department = models.CharField(max_length=255, blank=True, default='')

    # Canonical role model and explicit Department Head program scope.
    account_type = models.CharField(
        max_length=20, choices=ROLE_CHOICES, default='student', db_index=True,
    )
    program_scope = models.JSONField(default=list, blank=True)
    role_needs_review = models.BooleanField(default=False)

    # Student academic registration (separate from account activation/is_active).
    # Activation controls login/email confirmation; this controls academic workflow access.
    REGISTRATION_STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]
    registration_status = models.CharField(
        max_length=20, choices=REGISTRATION_STATUS_CHOICES, default='draft', db_index=True,
    )
    registration_department = models.CharField(max_length=255, blank=True, default='')
    registration_submitted_at = models.DateTimeField(null=True, blank=True)
    registration_approved_at = models.DateTimeField(null=True, blank=True)
    registration_reviewed_by = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_student_registrations',
    )
    registration_reason = models.TextField(blank=True, default='')
    registration_adviser = models.ForeignKey(
        'Faculty', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='registration_advisees',
        help_text="Assigned adviser selected during student academic registration.",
    )
    # Explicit, auditable grandfathering for legitimate pre-existing student
    # accounts only. Never set automatically for newly created accounts;
    # draft status alone is not proof of eligibility (migration 0014).
    registration_legacy_exempt = models.BooleanField(
        default=False, db_index=True,
        help_text="Grandfathered legacy student: registration gate waived for historical records.",
    )
    registration_attempts = models.PositiveIntegerField(default=0)

    # Centralized per-user handwritten signature (Profile page). Approval
    # workflows copy these bytes into immutable per-approval snapshots at
    # signing time; updating this field never alters past approvals.
    signature = models.FileField(
        upload_to='profile_signatures/', blank=True, null=True,
        help_text='Centralized digital signature maintained on the Profile page.',
    )

    objects = UserAccountManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        verbose_name = "User Account"
        verbose_name_plural = "User Accounts"

    def save(self, *args, **kwargs):
        # SQLite's AUTOINCREMENT never reuses a deleted ID. Assign the lowest
        # free ID explicitly so account numbers stay contiguous (1..N).
        if self._state.adding and self.userID is None:
            used_ids = set(
                type(self).objects.values_list('userID', flat=True)
            )
            next_id = 1
            while next_id in used_ids:
                next_id += 1
            self.userID = next_id
        super().save(*args, **kwargs)

    def __str__(self):
        return self.email

class RoleAssignment(models.Model):
    """Explicit faculty role grant (temporary or permanent) with full audit trail.

    Faculty accounts may hold concurrent panel, department_head and dean roles.
    Student and Admin remain separate account types and never hold these.
    """
    ROLE_CHOICES = [
        ('panel', 'Panel / Adviser'),
        ('department_head', 'Department Head'),
        ('dean', 'Dean'),
    ]
    user = models.ForeignKey(
        UserAccount, on_delete=models.CASCADE, related_name='role_assignments',
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, db_index=True)
    assigned_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='role_assignments_made',
    )
    assigned_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='role_assignments_revoked',
    )
    expired_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-assigned_at', '-id']

    def __str__(self):
        return f'{self.user_id}:{self.role}'

    @property
    def is_active(self):
        now = timezone.now()
        return (
            self.revoked_at is None
            and (self.expires_at is None or self.expires_at > now)
        )


class Faculty(models.Model):
    facultyID = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255, unique=True)
    title = models.CharField(max_length=255, blank=True, null=True)
    department = models.CharField(max_length=255, blank=True, null=True)
    user = models.OneToOneField(
        UserAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="faculty_profile",
        help_text="Optional login account linked to this faculty record.",
    )

    def __str__(self):
        return self.name


class PanelRegistration(models.Model):
    """Panel member self-registration/profile used for participation eligibility.

    This is separate from per-defense PanelApproval signatures. The e-signature
    stored here is the panel member's registered signature and may be reused by
    workflow services when an approved panelist records a defense decision.
    """

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]

    SOURCE_CHOICES = [
        ('SELF_REGISTERED', 'Self-registered (public application approved by Department Head)'),
        ('ADMIN_CREATED', 'Admin-created account'),
    ]

    registrationID = models.AutoField(primary_key=True)
    user = models.OneToOneField(
        UserAccount, on_delete=models.CASCADE, related_name='panel_registration',
    )
    faculty = models.ForeignKey(
        Faculty, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_registrations',
    )
    full_name = models.CharField(max_length=255)
    email = models.EmailField(max_length=255)
    department = models.CharField(max_length=255, blank=True, default='')
    signature = models.FileField(upload_to='panel_registration_signatures/', blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    registration_source = models.CharField(
        max_length=32, choices=SOURCE_CHOICES, default='SELF_REGISTERED', db_index=True,
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_panel_registrations',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at', '-registrationID']

    def __str__(self):
        return f'{self.full_name} ({self.status})'


class StudentProponent(models.Model):
    """Student registration proponent/member record.

    Kept separate from defense ApplicationDefense.proponents so academic
    registration can be reviewed before defense workflow records exist.
    """

    proponentID = models.AutoField(primary_key=True)
    student = models.ForeignKey(
        UserAccount, on_delete=models.CASCADE, related_name='registration_proponents',
    )
    name = models.CharField(max_length=255)
    email = models.EmailField(max_length=255, blank=True, default='')
    student_number = models.CharField(max_length=100, blank=True, default='')
    is_lead = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'proponentID']

    def __str__(self):
        return f'{self.name} ({self.student_id})'


class PendingRegistration(models.Model):
    """Pre-account registration application (student or panel).

    Submitted through the public registration pages *before* any login
    account exists. The applicant's password is stored only as a Django
    password hash; approval creates the real ``UserAccount`` (plus the
    linked proponent / panel-registration records) inside one transaction.
    ``edit_token_hash`` is retained for history only. Both existing and new
    applicants verify against ``password_hash`` until approval.
    """

    KIND_CHOICES = [
        ('student', 'Student'),
        ('panel', 'Panel Member'),
    ]
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]

    pendingID = models.AutoField(primary_key=True)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, db_index=True)
    first_name = models.CharField(max_length=255, blank=True, default='')
    last_name = models.CharField(max_length=255, blank=True, default='')
    full_name = models.CharField(max_length=255, blank=True, default='')
    email = models.EmailField(max_length=255, db_index=True)
    password_hash = models.CharField(max_length=255)
    edit_token_hash = models.CharField(max_length=128, blank=True, default='')
    department = models.CharField(max_length=255, blank=True, default='')
    adviser = models.ForeignKey(
        Faculty, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='pending_student_registrations',
        help_text='Assigned Adviser for pending student applications.',
    )
    proponents = models.JSONField(default=list, blank=True)
    signature = models.FileField(
        upload_to='pending_registration_signatures/', blank=True, null=True,
        help_text='Panel applicant e-signature, copied onto PanelRegistration on approval.',
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default='submitted', db_index=True,
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='reviewed_pending_registrations',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.TextField(blank=True, default='')
    created_user = models.OneToOneField(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='created_from_pending_registration',
    )
    attempts = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-pendingID']
        constraints = [
            models.UniqueConstraint(
                fields=['email'],
                condition=Q(status__in=['submitted', 'revision_required']),
                name='unique_active_pending_email',
            ),
        ]

    def __str__(self):
        return f'{self.email} ({self.kind}: {self.status})'

    @classmethod
    def open_applications(cls):
        # A declined applicant can still sign in and correct the same record.
        return cls.objects.filter(status__in=('submitted', 'revision_required', 'rejected'),
                                  created_user__isnull=True)

    @classmethod
    def for_sign_in(cls, email):
        # Older versions allowed fresh submissions after a decline.
        # Never authenticate an older record in place of the current one.
        rows = cls.objects.filter(email__iexact=email, created_user__isnull=True)
        return (rows.filter(status__in=('submitted', 'revision_required')).first()
                or rows.filter(status='rejected').first())


class Department(models.Model):
    """Departments governed by Superadmin; used to scope Department Heads."""

    departmentID = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255, unique=True)
    code = models.CharField(max_length=50, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Department'
        verbose_name_plural = 'Departments'
        ordering = ['name']

    def __str__(self):
        return self.name


class Manuscript(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('under_review', 'Under Review'),
        ('revision_required', 'Revision Required'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    VISIBILITY_CHOICES = [
        ('public', 'Public'),
        ('institution', 'Institution Only'),
        ('restricted', 'Restricted'),
    ]

    manuscriptID = models.AutoField(primary_key=True)
    title = models.CharField(max_length=200, help_text="Title of the manuscript")
    description = models.TextField(blank=True, help_text="Brief description or abstract of the manuscript")  
    pdf = models.FileField(upload_to='manuscripts/', help_text="Upload the PDF file here")
    created_at = models.DateTimeField(default=timezone.now, help_text="Timestamp of submission")
    user = models.ForeignKey(UserAccount, on_delete=models.CASCADE, related_name="manuscripts")

    # Repository publication state. New uploads must start as pending.
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
        db_index=True,
        help_text="Repository approval state.",
    )
    visibility = models.CharField(
        max_length=20,
        choices=VISIBILITY_CHOICES,
        default='institution',
        db_index=True,
        help_text="Who may view the approved manuscript.",
    )
    allow_download = models.BooleanField(
        default=False,
        help_text="Whether authorized viewers may download the PDF.",
    )
    keywords = models.CharField(
        max_length=500,
        blank=True,
        default='',
        help_text="Comma-separated research keywords.",
    )
    category = models.CharField(max_length=255, blank=True, default='')
    department = models.CharField(max_length=255, blank=True, default='')
    program = models.CharField(max_length=255, blank=True, default='')
    year_completed = models.PositiveSmallIntegerField(null=True, blank=True)
    application = models.ForeignKey(
        'ApplicationDefense',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='manuscripts',
        help_text="Final defense application containing the research group metadata.",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    view_count = models.PositiveIntegerField(default=0)
    download_count = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "Manuscript"
        verbose_name_plural = "Student Manuscripts"
        ordering = ['-created_at']

    def __str__(self):
        return self.title

class ApplicationDefense(models.Model):
    DEFENSE_TYPE_CHOICES = [
        ('concept', 'Concept Defense'),
        ('proposal', 'Proposal Defense'),
        ('final', 'Final Defense'),
    ]

    applicationID = models.AutoField(primary_key=True)
    defense_type = models.CharField(
        max_length=20,
        choices=DEFENSE_TYPE_CHOICES,
        null=True,
        blank=True,
        db_index=True,
        help_text="Defense stage. Older records may be blank.",
    )
    department = models.CharField(max_length=255, null=True, blank=True)
    research_title = models.TextField(null=True, blank=True)
    lead_researcher = models.CharField(max_length=255, null=True, blank=True)
    lead_contactno = models.CharField(max_length=15, null=True, blank=True)
    co_researcher = models.CharField(max_length=255, blank=True, null=True)
    co_researcher1 = models.CharField(max_length=255, blank=True, null=True)
    co_researcher2 = models.CharField(max_length=255, blank=True, null=True)
    co_researcher3 = models.CharField(max_length=255, blank=True, null=True)
    co_researcher4 = models.CharField(max_length=255, blank=True, null=True)
    datetime_defense = models.CharField(max_length=255,null=True, blank=True)
    place_defense = models.CharField(max_length=255, null=True, blank=True)
    adviser = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="application_adviser")
    panel_chair = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="application_chair")
    panel1 = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="application_panel1")
    panel2 = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="application_panel2")
    panel3 = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="application_panel3")
    documenter = models.CharField(max_length=255, null=True, blank=True)
    pdf_file = models.FileField(upload_to='defense_application/', blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(UserAccount, on_delete=models.CASCADE, related_name="application_defenses")

    # --- Stateful defense workflow (legacy fields above are preserved) ---
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('pending', 'Pending Review'),
        ('adviser_endorsed', 'Adviser Endorsed'),
        ('panel_review', 'Panel Review'),
        ('recommended', 'Recommended by Department Head'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    current_attempt = models.PositiveIntegerField(default=1)
    panel_locked = models.BooleanField(default=False)
    # Dynamic proponent rows: [{"name": "...", "email": "...", "user": id|null}]
    proponents = models.JSONField(default=list, blank=True)
    form_data = models.JSONField(default=dict, blank=True)
    decision_reason = models.TextField(blank=True, default='')

    # Explicit defense approval chain (auditable; legacy status preserved).
    adviser_endorsed_at = models.DateTimeField(null=True, blank=True)
    adviser_endorsed_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='endorsed_defense_applications',
    )
    panel_review_completed_at = models.DateTimeField(null=True, blank=True)
    dh_recommended_at = models.DateTimeField(null=True, blank=True)
    dh_recommended_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='recommended_defense_applications',
    )
    dean_approved_at = models.DateTimeField(null=True, blank=True)
    dean_approved_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='final_approved_defense_applications',
    )
    final_approval_signature = models.FileField(
        upload_to='defense_final_signatures/', blank=True, null=True,
    )
    group_members = models.ManyToManyField(
        UserAccount, blank=True, related_name='research_group_applications',
        help_text="Accounts allowed to edit/submit this research group's application.",
    )
    # The approved Panel Nomination is the source of truth for the faculty
    # roster. The snapshot below freezes that roster for this submission so a
    # later nomination revision can never rewrite a historical Word form.
    nomination = models.ForeignKey(
        'PanelApplication', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='defenses',
    )
    faculty_roster = models.JSONField(default=list, blank=True)

    class Meta:
        verbose_name = "Application Defense"
        verbose_name_plural = "Student Application Defenses"
        indexes = [
            models.Index(fields=['department', 'status'], name='appdefense_dept_status_idx'),
        ]

    def __str__(self):
        return self.research_title or f'Application {self.applicationID}'

class PanelAssignment(models.Model):
    """A Department Head's assignment of a faculty member to a defense panel.

    A declining member is retained (is_active=False) so the response history is
    never lost. A replacement gets a new row for the same application/attempt.
    """

    POSITION_CHOICES = [
        ('panel_chair', 'Panel Chair'),
        ('adviser', 'Adviser'),
        ('panel1', 'Member 1'),
        ('panel2', 'Member 2'),
        ('panel3', 'Member 3'),
        ('extra', 'Additional Member'),
    ]
    RESPONSE_CHOICES = [
        ('assigned', 'Assigned'),
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('declined', 'Declined'),
    ]

    assignmentID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='panel_assignments'
    )
    panelist = models.ForeignKey(
        Faculty, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_assignments',
    )
    position = models.CharField(max_length=20, choices=POSITION_CHOICES, default='extra')
    slot = models.PositiveIntegerField(default=0, help_text='Ordering for additional members.')
    attempt = models.PositiveIntegerField(default=1)
    response = models.CharField(max_length=20, choices=RESPONSE_CHOICES, default='pending')
    # Only nomination and direct assignments represent an invitation.
    source = models.CharField(max_length=16, default='direct', choices=[
        ('direct', 'Direct invitation'), ('nomination', 'Nomination invitation'),
        ('roster', 'Approved membership'), ('adviser', 'Adviser assignment'),
    ])
    response_reason = models.TextField(blank=True, default='')
    responded_at = models.DateTimeField(null=True, blank=True)
    assigned_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_assignments_made',
    )
    is_active = models.BooleanField(default=True)
    is_correction = models.BooleanField(default=False)
    superseded_by = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='supersedes',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['attempt', 'position', 'slot', 'assignmentID']
        constraints = [
            models.UniqueConstraint(
                fields=['application', 'panelist', 'attempt'],
                condition=models.Q(is_active=True),
                name='uniq_active_panelist_per_attempt',
            ),
        ]
        indexes = [
            models.Index(
                fields=['panelist', 'is_active', 'response', 'attempt'],
                name='panelassign_panelist_state_idx',
            ),
        ]

    def __str__(self):
        return f'{self.panelist} -> {self.application_id} ({self.response})'


class PanelApproval(models.Model):
    """Signed decision for a specific panelist / application attempt."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]

    approvalID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='panel_approvals'
    )
    assignment = models.ForeignKey(
        PanelAssignment, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='approvals',
    )
    panelist = models.ForeignKey(
        Faculty, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_approvals',
    )
    reviewer = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_approvals',
    )
    attempt = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    signature = models.FileField(upload_to='signatures/', blank=True, null=True)
    comments = models.TextField(blank=True, default='')
    reason = models.TextField(blank=True, default='')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-approvalID']
        constraints = [
            models.UniqueConstraint(
                fields=['application', 'panelist', 'attempt'],
                name='uniq_panel_approval_per_attempt',
            ),
        ]

    def __str__(self):
        return f'{self.panelist} {self.status} ({self.application_id})'


class AcademicPeriod(models.Model):
    """Retained for existing installations only; no active reporting or management API."""
    year = models.PositiveSmallIntegerField()
    semester = models.CharField(max_length=60)
    start = models.DateField()
    end = models.DateField()

    class Meta:
        ordering = ['-start']
        constraints = [
            models.CheckConstraint(condition=Q(end__gte=models.F('start')), name='academic_period_dates'),
            models.UniqueConstraint(fields=['year', 'semester'], name='unique_academic_semester'),
        ]


class DefenseVenue(models.Model):
    """Legacy inventory. Scheduling uses the defense's free-text location only."""
    name = models.CharField(max_length=120)
    key = models.CharField(max_length=360, unique=True)
    capacity = models.PositiveIntegerField()
    active = models.BooleanField(default=True)


class UnavailableSlot(models.Model):
    venue = models.ForeignKey(DefenseVenue, null=True, on_delete=models.CASCADE)
    faculty = models.ForeignKey(Faculty, null=True, on_delete=models.CASCADE)
    date = models.DateField(db_index=True)
    start_time = models.TimeField()
    end_time = models.TimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(venue__isnull=True, faculty__isnull=False)
                                   | Q(venue__isnull=False, faculty__isnull=True), name='one_block_owner'),
            models.CheckConstraint(condition=Q(end_time__gt=models.F('start_time')), name='positive_block'),
        ]


class DefenseSchedule(models.Model):
    STATUS_CHOICES = [
        ('proposed', 'Proposed'),
        ('confirmed', 'Confirmed'),
        ('cancelled', 'Cancelled'),
    ]

    scheduleID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='schedules'
    )
    stage = models.CharField(max_length=20, blank=True, default='')
    attempt = models.PositiveIntegerField(default=1)
    defense_date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField(null=True, blank=True)
    venue_or_link = models.CharField(max_length=500, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='proposed')
    created_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='schedules_created',
    )
    confirmed_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='schedules_confirmed',
    )
    proposed_at = models.DateTimeField(auto_now_add=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['defense_date', 'start_time']
        indexes = [
            models.Index(
                fields=['status', 'defense_date', 'start_time'],
                name='defschedule_status_date_idx',
            ),
        ]

    def __str__(self):
        return f'{self.stage} {self.defense_date} {self.start_time}'


class Notification(models.Model):
    notificationID = models.AutoField(primary_key=True)
    recipient = models.ForeignKey(
        UserAccount, on_delete=models.CASCADE, related_name='notifications'
    )
    category = models.CharField(max_length=50, default='workflow')
    title = models.CharField(max_length=255)
    message = models.TextField(blank=True, default='')
    link = models.CharField(max_length=500, blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False)
    is_dismissed = models.BooleanField(default=False)
    dismissed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.category}: {self.title}'


class SystemSetting(models.Model):
    """Shared RKIVE settings (ISO numbering and similar governance values)."""

    settingID = models.AutoField(primary_key=True)
    key = models.CharField(max_length=120, unique=True)
    value = models.TextField(blank=True, default='')
    description = models.TextField(blank=True, default='')
    updated_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='settings_updated',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['key']

    def __str__(self):
        return f'{self.key} = {self.value}'


class OfficialTemplate(models.Model):
    """Admin-managed official Word templates, one active set per form/stage."""

    CODE_CHOICES = [
        ('application', 'Concept Application Form'),
        ('proposal', 'Proposal Application Form'),
        ('final', 'Final Application Form'),
        ('panel', 'Panel Nomination Form'),
    ]

    templateID = models.AutoField(primary_key=True)
    code = models.CharField(max_length=30, choices=CODE_CHOICES, unique=True)
    name = models.CharField(max_length=255, blank=True, default='')
    form_number = models.CharField(max_length=100, blank=True, default='')
    revision = models.CharField(max_length=50, blank=True, default='')
    effective_date = models.DateField(null=True, blank=True)
    file = models.FileField(upload_to='official_templates/', blank=True, null=True)
    is_active = models.BooleanField(default=True)
    updated_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='official_templates_updated',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return f'{self.code} ({self.form_number or self.name or self.templateID})'


class PanelApplication(models.Model):
    panelID = models.AutoField(primary_key=True)
    research_title = models.TextField(blank=True, null=True)
    lead_researcher = models.CharField(max_length=255, blank=True, null=True)
    co_researcher = models.CharField(max_length=255, blank=True, null=True)
    co_researcher1 = models.CharField(max_length=255, blank=True, null=True)
    co_researcher2 = models.CharField(max_length=255, blank=True, null=True)
    co_researcher3 = models.CharField(max_length=255, blank=True, null=True)
    co_researcher4 = models.CharField(max_length=255, blank=True, null=True)
    adviser = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="panel_adviser")
    panel_chair = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="panel_chair")
    panel1 = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="panel_panel1")
    panel2 = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="panel_panel2")
    panel3 = models.ForeignKey(Faculty, on_delete=models.SET_NULL, null=True, blank=True, related_name="panel_panel3")
    docx_file = models.FileField(upload_to='panel_nomination/')
    pdf_file = models.FileField(upload_to='panel_nomination/')
    created_at = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(UserAccount, on_delete=models.CASCADE, related_name="panel_defenses")

    # --- Stateful panel-nomination workflow (legacy columns preserved) ---
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('pending', 'Pending Review'),
        ('adviser_approved', 'Adviser Approved'),
        ('panel_invited', 'Panel Invitations Sent'),
        ('replacement_required', 'Replacement Required'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]
    department = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    current_attempt = models.PositiveIntegerField(default=1)
    decision_reason = models.TextField(blank=True, default='')
    adviser_approved_at = models.DateTimeField(null=True, blank=True)
    adviser_approved_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='adviser_approved_nominations',
    )
    department_head_approved_at = models.DateTimeField(null=True, blank=True)
    department_head_approved_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='dh_approved_nominations',
    )
    # Dynamic proponent rows: [{"name": "...", "email": "...", "user": id|null}]
    proponents = models.JSONField(default=list, blank=True)
    # Ordered snapshot of the approved/proposed faculty roster.
    faculty_roster = models.JSONField(default=list, blank=True)
    form_data = models.JSONField(default=dict, blank=True)
    group_members = models.ManyToManyField(
        UserAccount, blank=True, related_name='research_group_nominations',
        help_text="Accounts allowed to edit/submit this research group's nomination.",
    )

    class Meta:
        verbose_name = "Panel Defense"
        verbose_name_plural = "Student Panel Defenses"

    def __str__(self):
        return self.research_title


class NominationDecision(models.Model):
    """Append-only decision history. Signature bytes never reference a mutable profile."""
    nomination = models.ForeignKey(PanelApplication, on_delete=models.CASCADE, related_name='decisions')
    attempt = models.PositiveIntegerField()
    role = models.CharField(max_length=32)
    actor_id = models.PositiveBigIntegerField()
    reviewer = models.CharField(max_length=255)
    decision = models.CharField(max_length=32)
    comments = models.TextField(blank=True)
    decided_at = models.DateTimeField()
    signature = models.BinaryField(null=True, editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['nomination', 'attempt', 'role', 'actor_id'],
                                    name='unique_nomination_decision'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError('Nomination decisions are immutable.')
        super().save(*args, **kwargs)


class SubmissionReview(models.Model):
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('revision_required', 'Revision Required'),
    ]
    reviewID = models.AutoField(primary_key=True)
    reviewer = models.ForeignKey(
        Faculty,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviews",
    )
    reviewed_by = models.ForeignKey(
        UserAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="submission_reviews",
        help_text="Login account that recorded this decision.",
    )
    
    # Generic Foreign Key (Allows linking to either ApplicationDefense or PanelApplication)
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE, null=True, blank=True)
    object_id = models.PositiveIntegerField(null=True, blank=True,)
    related_object = GenericForeignKey('content_type', 'object_id')

    comments = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', null=True, blank=True)
    reviewed_at = models.DateTimeField(auto_now_add=True, null=True, blank=True,)

    def __str__(self):
        reviewer_name = self.reviewer.name if self.reviewer else 'Unknown reviewer'
        return f"Review by {reviewer_name} - {self.status}"


class ManuscriptBookmark(models.Model):
    bookmarkID = models.AutoField(primary_key=True)
    user = models.ForeignKey(UserAccount, on_delete=models.CASCADE, related_name='manuscript_bookmarks')
    manuscript = models.ForeignKey(Manuscript, on_delete=models.CASCADE, related_name='bookmarks')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Manuscript Bookmark'
        verbose_name_plural = 'Manuscript Bookmarks'
        constraints = [
            models.UniqueConstraint(fields=['user', 'manuscript'], name='uniq_user_manuscript_bookmark'),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f'{self.user_id} -> {self.manuscript_id}'


class AuditLog(models.Model):
    """System and academic administration audit trail."""

    logID = models.AutoField(primary_key=True)
    actor = models.ForeignKey(
        UserAccount,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audit_logs',
    )
    action = models.CharField(max_length=120, db_index=True)
    target_type = models.CharField(max_length=120, blank=True, default='')
    target_id = models.CharField(max_length=64, blank=True, default='')
    summary = models.TextField(blank=True, default='')
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Audit Log'
        verbose_name_plural = 'Audit Logs'
        ordering = ['-created_at']

    def __str__(self):
        actor = getattr(self.actor, 'email', 'system')
        return f'{self.created_at:%Y-%m-%d %H:%M} {actor} {self.action}'


class MentorshipRequest(models.Model):
    """Formal student request for an adviser; response history is retained."""

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('accepted', 'Accepted'),
        ('declined', 'Declined'),
    ]

    requestID = models.AutoField(primary_key=True)
    requester = models.ForeignKey(
        UserAccount, on_delete=models.CASCADE, related_name='mentorship_requests'
    )
    panelist = models.ForeignKey(
        Faculty, on_delete=models.CASCADE, related_name='mentorship_requests'
    )
    nomination = models.ForeignKey(
        PanelApplication, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='mentorship_requests',
    )
    research_title = models.CharField(max_length=500, blank=True, default='')
    message = models.TextField(blank=True, default='')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending', db_index=True)
    response_note = models.TextField(blank=True, default='')
    responded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-requestID']

    def __str__(self):
        return f'{self.research_title}: {self.panelist} ({self.status})'


class DefenseEndorsement(models.Model):
    """Adviser's official approval for defense, required before scheduling."""

    endorsementID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='endorsements'
    )
    adviser = models.ForeignKey(
        Faculty, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='defense_endorsements',
    )
    reviewer = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='defense_endorsements',
    )
    endorsed = models.BooleanField(default=False)
    comments = models.TextField(blank=True, default='')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-endorsementID']

    def __str__(self):
        return f'{self.application}: {"endorsed" if self.endorsed else "withheld"}'

class DefenseApprovalRecord(models.Model):
    """Auditable role-based defense approval/recommendation/return record.

    Complements existing PanelApproval (panel member decisions/signatures) and
    DefenseEndorsement (adviser endorsement). Used for adviser endorsement,
    Department Head recommendation, and Dean final approval history.
    """

    ACTION_CHOICES = [
        ('adviser_endorsed', 'Adviser Endorsed'),
        ('adviser_returned', 'Adviser Returned'),
        ('dh_recommended', 'Department Head Recommended'),
        ('dh_returned', 'Department Head Returned'),
        ('dean_approved', 'Dean Final Approved'),
        ('dean_returned', 'Dean Returned'),
    ]

    recordID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='approval_records'
    )
    actor = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='defense_approval_actions',
    )
    role = models.CharField(max_length=30, blank=True, default='')
    action = models.CharField(max_length=40, choices=ACTION_CHOICES)
    attempt = models.PositiveIntegerField(default=1)
    comments = models.TextField(blank=True, default='')
    signature = models.FileField(upload_to='defense_approval_signatures/', blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-recordID']

    def __str__(self):
        return f'{self.application_id} {self.action} ({self.role})'


class GradingRubric(models.Model):
    """Versioned CITC rubric. Scores keep a snapshot of the version used."""

    rubricID = models.AutoField(primary_key=True)
    name = models.CharField(max_length=255)
    version = models.CharField(max_length=50, default='1.0')
    description = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='grading_rubrics',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', '-version']

    def __str__(self):
        return f'{self.name} v{self.version}'


class RubricCriterion(models.Model):
    criterionID = models.AutoField(primary_key=True)
    rubric = models.ForeignKey(
        GradingRubric, on_delete=models.CASCADE, related_name='criteria'
    )
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default='')
    max_score = models.DecimalField(max_digits=6, decimal_places=2, default=100)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['order', 'criterionID']

    def __str__(self):
        return self.name


class PanelScore(models.Model):
    """One panelist's criterion score, tied to the rubric used at scoring time."""

    scoreID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='panel_scores'
    )
    panelist = models.ForeignKey(
        Faculty, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_scores',
    )
    reviewer = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='panel_scores',
    )
    rubric = models.ForeignKey(
        GradingRubric, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='scores',
    )
    rubric_snapshot = models.JSONField(default=dict, blank=True)
    criterion = models.ForeignKey(
        RubricCriterion, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='scores',
    )
    criterion_name = models.CharField(max_length=255, blank=True, default='')
    score = models.DecimalField(max_digits=6, decimal_places=2)
    max_score = models.DecimalField(max_digits=6, decimal_places=2, default=100)
    attempt = models.PositiveIntegerField(default=1)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-recorded_at', '-scoreID']
        constraints = [
            models.UniqueConstraint(
                fields=['application', 'panelist', 'rubric', 'criterion', 'attempt'],
                name='uniq_panel_score_per_attempt',
            ),
        ]

    def __str__(self):
        return f'{self.panelist}: {self.criterion_name} {self.score}/{self.max_score}'


class RevisionItem(models.Model):
    """A panel revision requirement with separate student and panel states."""

    itemID = models.AutoField(primary_key=True)
    application = models.ForeignKey(
        ApplicationDefense, on_delete=models.CASCADE, related_name='revision_items'
    )
    approval = models.ForeignKey(
        PanelApproval, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='revision_items',
    )
    requirement = models.TextField()
    student_addressed = models.BooleanField(default=False)
    student_note = models.TextField(blank=True, default='')
    student_addressed_at = models.DateTimeField(null=True, blank=True)
    panel_verified = models.BooleanField(default=False)
    panel_note = models.TextField(blank=True, default='')
    panel_verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['itemID']

    def __str__(self):
        return self.requirement[:80]


class DepartmentalClearance(models.Model):
    """Department Head clearance after grades and verified revisions."""

    clearanceID = models.AutoField(primary_key=True)
    application = models.OneToOneField(
        ApplicationDefense, on_delete=models.CASCADE, related_name='clearance'
    )
    head = models.ForeignKey(
        UserAccount, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='departmental_clearances',
    )
    final_grade = models.CharField(max_length=20, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    granted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f'Clearance for {self.application} ({self.final_grade or "pending"})'


class ReviewQueueClear(models.Model):
    """Per-reviewer, per-queue cleared state persisted in the database.

    Only reviewed/decided items may be cleared; validation is server-side so a
    client can never clear pending or actionable work. Clearing never alters
    academic records, approvals, signatures or history.
    """

    QUEUE_CHOICES = [
        ('student_registrations', 'Student Registrations'),
        ('panel_nominations', 'Panel Nominations'),
        ('concept_defense', 'Concept Defense'),
        ('proposal_defense', 'Proposal Defense'),
        ('final_defense', 'Final Defense'),
    ]

    id = models.AutoField(primary_key=True)
    user = models.ForeignKey(
        UserAccount, on_delete=models.CASCADE, related_name='review_queue_clears',
    )
    queue = models.CharField(max_length=32, choices=QUEUE_CHOICES)
    item_key = models.CharField(max_length=255)
    cleared_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-cleared_at', '-id']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'queue', 'item_key'],
                name='uniq_review_queue_clear_user_queue_key',
            ),
        ]

    def __str__(self):
        return f'{self.user_id} {self.queue} {self.item_key}'
