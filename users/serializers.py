from rest_framework import serializers
from django.contrib.contenttypes.models import ContentType
from users.models import ApplicationDefense, AuditLog, PanelApplication, Faculty, SubmissionReview, Manuscript
from users.services import (
    get_adviser_name,
    get_author_names,
    get_panel_member_names,
)


class ManuscriptRepositorySerializer(serializers.ModelSerializer):
    authors = serializers.SerializerMethodField()
    adviser = serializers.SerializerMethodField()
    panel_members = serializers.SerializerMethodField()
    keywords = serializers.SerializerMethodField()
    year_completed = serializers.SerializerMethodField()

    class Meta:
        model = Manuscript
        fields = [
            'manuscriptID',
            'title',
            'description',
            'authors',
            'adviser',
            'panel_members',
            'department',
            'program',
            'year_completed',
            'keywords',
            'category',
            'status',
            'visibility',
            'allow_download',
            'approved_at',
            'published_at',
            'view_count',
            'download_count',
        ]

    def get_authors(self, obj):
        return get_author_names(obj)

    def get_adviser(self, obj):
        return get_adviser_name(obj)

    def get_panel_members(self, obj):
        return get_panel_member_names(obj)

    def get_keywords(self, obj):
        return [
            keyword.strip()
            for keyword in (obj.keywords or '').split(',')
            if keyword.strip()
        ]

    def get_year_completed(self, obj):
        return obj.year_completed or obj.created_at.year


class ApplicationDefenseSerializer(serializers.ModelSerializer):
    class Meta:
        model = ApplicationDefense
        fields = '__all__'

class PanelApplicationSerializer(serializers.ModelSerializer):
    class Meta:
        model = PanelApplication
        fields = '__all__' 

class SubmissionReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = SubmissionReview
        fields = '__all__'

class ContentTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ContentType
        fields = ['id', 'app_label', 'model']

class FacultySerializer(serializers.ModelSerializer):
    # The linked login account's department is the affiliation the academic
    # workflow checks for Adviser/Panel eligibility; expose it alongside the
    # Faculty record's own department so clients can group by the effective
    # department without a second request.
    user_department = serializers.SerializerMethodField()

    class Meta:
        model = Faculty
        fields = ['facultyID', 'name', 'title', 'department', 'user', 'user_department']

    def get_user_department(self, obj):
        return getattr(obj.user, 'department', '') or '' if obj.user_id else ''


class FacultyAdminSerializer(serializers.ModelSerializer):
    user_email = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()

    class Meta:
        model = Faculty
        fields = ['facultyID', 'name', 'title', 'department', 'user', 'user_email', 'user_name']

    def get_user_email(self, obj):
        return getattr(obj.user, 'email', None)

    def get_user_name(self, obj):
        u = obj.user
        if not u:
            return None
        return f'{u.first_name or ""} {u.last_name or ""}'.strip() or u.email


class AuditLogSerializer(serializers.ModelSerializer):
    actor_email = serializers.SerializerMethodField()

    class Meta:
        model = AuditLog
        fields = [
            'logID', 'action', 'target_type', 'target_id', 'summary',
            'metadata', 'ip_address', 'created_at', 'actor', 'actor_email',
        ]
        read_only_fields = fields

    def get_actor_email(self, obj):
        return getattr(obj.actor, 'email', None)