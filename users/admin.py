from django.contrib import admin
from django import forms

from .models import (
    UserAccount, Faculty, Manuscript, ApplicationDefense, PanelApplication,
    SubmissionReview, ManuscriptBookmark, PendingRegistration,
)
from .services import PublicationBlocked, record_manuscript_review


class AccountForm(forms.ModelForm):
    def clean_email(self):
        email = self.cleaned_data['email']
        if (self.instance.email.lower() != email.lower()
                and PendingRegistration.open_applications().filter(email__iexact=email).exists()):
            raise forms.ValidationError('This application needs academic approval.')
        return email


class UserAccountAdmin(admin.ModelAdmin):
    form = AccountForm
    # 3-account UI model: Student/User, Admin, Adviser/Panel. Underlying role flags
    # remain for compatibility but are not shown in Django admin.
    list_display = ('userID', 'email', 'first_name', 'last_name', 'account_type_display', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('userID', 'email', 'first_name', 'last_name')
    fields = (
        'email', 'first_name', 'last_name',
        'account_type_display', 'is_active',
        'last_login', 'groups', 'user_permissions',
    )
    readonly_fields = ('account_type_display', 'last_login')

    @admin.display(description='Account type')
    def account_type_display(self, obj):
        if obj.is_staff or obj.is_superuser:
            return 'Admin'
        if obj.is_faculty:
            return 'Adviser/Panel'
        return 'Student/User'

class FacultyAdmin(admin.ModelAdmin):
    list_display = ('facultyID', 'name', 'title', 'department', 'user')
    search_fields = ('facultyID', 'name', 'title', 'department')
    list_filter = ('department',)

class ManuscriptAdmin(admin.ModelAdmin):
    list_display = (
        'manuscriptID', 'title', 'user', 'status', 'visibility',
        'allow_download', 'category', 'department', 'program', 'year_completed',
        'application', 'approved_at', 'published_at', 'created_at',
    )
    search_fields = ('title', 'description', 'keywords', 'category', 'department', 'program', 'user__email')
    list_filter = ('status', 'visibility', 'allow_download', 'year_completed', 'department', 'category')
    readonly_fields = ('status', 'approved_at', 'published_at')

    actions = ['approve_selected', 'reject_selected', 'request_revision_selected']

    @admin.action(description='Approve selected manuscripts for the repository')
    def approve_selected(self, request, queryset):
        approved = 0
        for manuscript in queryset:
            try:
                record_manuscript_review(manuscript, 'approved', request.user)
                approved += 1
            except PublicationBlocked as exc:
                self.message_user(request, f'{manuscript.title}: {exc}', level='ERROR')
        self.message_user(request, f'{approved} manuscript(s) approved.')

    @admin.action(description='Reject selected manuscripts')
    def reject_selected(self, request, queryset):
        for manuscript in queryset:
            record_manuscript_review(manuscript, 'rejected', request.user)
        self.message_user(request, f'{queryset.count()} manuscript(s) rejected.')

    @admin.action(description='Request revision for selected manuscripts')
    def request_revision_selected(self, request, queryset):
        for manuscript in queryset:
            record_manuscript_review(manuscript, 'revision_required', request.user)
        self.message_user(request, f'{queryset.count()} manuscript(s) marked for revision.')

class ApplicationDefenseAdmin(admin.ModelAdmin):
    list_display = (
        'applicationID', 'defense_type', 'user', 'department', 'lead_researcher', 'lead_contactno',
        'co_researcher', 'co_researcher1', 'co_researcher2', 'co_researcher3', 'co_researcher4',
        'research_title', 'datetime_defense', 'place_defense',
        'panel_chair', 'adviser', 'panel1', 'panel2', 'panel3',
        'documenter', 'pdf_file', 'created_at'
    )
    search_fields = (
        'department', 'lead_researcher', 'research_title',
        'panel_chair', 'adviser', 'panel1', 'panel2', 'panel3', 'documenter'
    )
    list_filter = ('defense_type', 'department')

class PanelApplicationAdmin(admin.ModelAdmin):
    list_display = (
        'panelID', 'user', 'research_title', 'lead_researcher',
        'co_researcher', 'co_researcher1', 'co_researcher2', 'co_researcher3', 'co_researcher4',
        'adviser', 'panel_chair', 'panel1', 'panel2', 'panel3', 'pdf_file', 'created_at'
    )
    search_fields = (
        'research_title', 'lead_researcher',
        'panel_chair', 'adviser', 'panel1', 'panel2', 'panel3'
    )

class SubmissionReviewAdmin(admin.ModelAdmin):
    list_display = (
        'reviewID', 'reviewer', 'reviewed_by', 'content_type', 'object_id',
        'related_object', 'comments', 'status', 'reviewed_at'
    )
    search_fields = (
        'reviewer__name', 'reviewed_by__email',
        'application_defense__research_title', 'panel_application__research_title',
    )
    list_filter = ('status', 'reviewed_at')
    readonly_fields = ('reviewed_at',)

class ManuscriptBookmarkAdmin(admin.ModelAdmin):
    list_display = ('bookmarkID', 'user', 'manuscript', 'created_at')
    search_fields = ('user__email', 'manuscript__title')
    list_filter = ('created_at',)


admin.site.register(UserAccount, UserAccountAdmin)
admin.site.register(Faculty, FacultyAdmin)
admin.site.register(Manuscript, ManuscriptAdmin)
admin.site.register(ApplicationDefense, ApplicationDefenseAdmin)
admin.site.register(PanelApplication, PanelApplicationAdmin)
admin.site.register(SubmissionReview, SubmissionReviewAdmin)
admin.site.register(ManuscriptBookmark, ManuscriptBookmarkAdmin)
