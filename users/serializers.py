from rest_framework import serializers
from django.contrib.contenttypes.models import ContentType
from users.models import ApplicationDefense, PanelApplication, Faculty, SubmissionReview, Manuscript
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
            'status',
            'visibility',
            'allow_download',
            'approved_at',
            'published_at',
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
    class Meta:
        model = Faculty
        fields = '__all__'