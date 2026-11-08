from django.db import models
from django.conf import settings
from django.utils import timezone
from .managers import UserAccountManager
from django.contrib.auth.models import AbstractBaseUser, PermissionsMixin
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType

class UserAccount(AbstractBaseUser, PermissionsMixin):
    userID = models.AutoField(primary_key=True)
    email = models.EmailField(unique=True, max_length=255)
    password = models.CharField(max_length=100)
    first_name = models.CharField(max_length=255)
    last_name = models.CharField(max_length=255)

    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    is_superuser = models.BooleanField(default=False)
    is_dean = models.BooleanField(default=False)
    is_headdept = models.BooleanField(default=False)
    is_faculty = models.BooleanField(default=False)
    is_student = models.BooleanField(default=True)
    
    objects = UserAccountManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        verbose_name = "User Account"
        verbose_name_plural = "User Accounts"

    def __str__(self):
        return self.email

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

    class Meta:
        verbose_name = "Application Defense"
        verbose_name_plural = "Student Application Defenses"

    def __str__(self):
        return self.research_title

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

    class Meta:
        verbose_name = "Panel Defense"
        verbose_name_plural = "Student Panel Defenses"

    def __str__(self):
        return self.research_title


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
