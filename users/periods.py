"""Reporting windows only. Period selection must never grant access."""
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import AcademicPeriod, SystemSetting
from .services import has_role, is_admin, log_audit


def period_ranges(key):
    if not key:
        return []
    kind, _, raw = key.partition(':')
    if kind not in ('year', 'term') or not raw.isascii() or not raw.isdigit() or len(raw) > 12:
        raise serializers.ValidationError({'period': 'Invalid academic period.'})
    rows = AcademicPeriod.objects.filter(**{'year' if kind == 'year' else 'pk': int(raw)})
    ranges = list(rows.values_list('start', 'end'))
    if not ranges:
        raise serializers.ValidationError({'period': 'Unknown academic period.'})
    return ranges


def in_period(rows, ranges, field=None):
    if not ranges:
        return rows
    if not field:
        rows = rows.alias(period_date=Coalesce('submitted_at', 'created_at'))
        field = 'period_date__date'
    condition = Q()
    for start, end in ranges:
        condition |= Q(**{f'{field}__range': (start, end)})
    return rows.filter(condition)


def includes(ranges, value):
    if not ranges:
        return True
    day = str(value or '')[:10]
    return any(start.isoformat() <= day <= end.isoformat() for start, end in ranges)


class PeriodSerializer(serializers.ModelSerializer):
    year = serializers.IntegerField(min_value=1900, max_value=9998)
    current = serializers.SerializerMethodField()

    class Meta:
        model = AcademicPeriod
        fields = ('id', 'year', 'semester', 'start', 'end', 'current')
        validators = []

    def get_current(self, row):
        return row.start <= timezone.localdate() <= row.end

    def validate(self, values):
        year, start, end = values['year'], values['start'], values['end']
        if start > end or start.year < year or end.year > year + 1:
            raise serializers.ValidationError(f'Choose an ordered date range within {year}–{year + 1}.')
        values['semester'] = ' '.join(values['semester'].split())
        others = AcademicPeriod.objects.exclude(pk=self.instance.pk if self.instance else None)
        if others.filter(year=year, semester__iexact=values['semester']).exists():
            raise serializers.ValidationError('That semester already exists in this academic year.')
        if others.filter(start__lte=end, end__gte=start).exists():
            raise serializers.ValidationError('The dates overlap another semester. Both endpoints are included.')
        if others.filter(Q(year__lt=year, end__gte=start) | Q(year__gt=year, start__lte=end)).exists():
            raise serializers.ValidationError('Keep academic years in chronological order.')
        return values


class PeriodView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if not is_admin(request.user) and not any(
                has_role(request.user, role) for role in ('dean', 'department_head', 'panel')):
            raise PermissionDenied()
        return Response(PeriodSerializer(AcademicPeriod.objects.all(), many=True).data)

    @transaction.atomic
    def post(self, request, pk=None):
        if not is_admin(request.user):
            raise PermissionDenied()
        guard, _ = SystemSetting.objects.get_or_create(key='academic_period_lock')
        SystemSetting.objects.filter(pk=guard.pk).update(value=F('value'))
        row = get_object_or_404(AcademicPeriod, pk=pk) if pk else None
        previous = dict(PeriodSerializer(row).data) if row else None
        form = PeriodSerializer(row, data=request.data)
        form.is_valid(raise_exception=True)
        period = form.save()
        log_audit(request.user, 'period.updated' if pk else 'period.created', period,
                  summary=f'{period.year}–{period.year + 1} · {period.semester}',
                  metadata={'previous': previous, 'current': dict(form.data)}, request=request)
        return Response(form.data, status=200 if pk else 201)
