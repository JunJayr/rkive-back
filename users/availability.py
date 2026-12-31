"""Personal availability for panelists and advisers."""
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import DefenseSchedule, UnavailableSlot
from .services import get_faculty_profile, has_role, is_admin
from .workflow_services import _schedule_overlap, lock_booking_changes, schedule_faculty_ids


class Block(serializers.ModelSerializer):
    start_time = serializers.TimeField(format='%H:%M', input_formats=['%H:%M'])
    end_time = serializers.TimeField(format='%H:%M', input_formats=['%H:%M'])

    class Meta:
        model = UnavailableSlot
        fields = ('id', 'date', 'start_time', 'end_time')

    def validate(self, values):
        if values['date'] < timezone.localdate():
            raise serializers.ValidationError('Choose today or a future date.')
        if values['end_time'] <= values['start_time']:
            raise serializers.ValidationError('End time must be after start time.')
        return values


def owner(user):
    faculty = get_faculty_profile(user)
    if not faculty or is_admin(user) or not has_role(user, 'panel'):
        raise PermissionDenied()
    return faculty


class BlockView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = UnavailableSlot.objects.filter(faculty=owner(request.user)).order_by('date', 'start_time')
        return Response(Block(rows, many=True).data)

    @transaction.atomic
    def post(self, request):
        faculty = owner(request.user)
        if 'venue' in request.data:
            raise PermissionDenied()
        form = Block(data=request.data)
        form.is_valid(raise_exception=True)
        values = form.validated_data
        lock_booking_changes()
        overlap = _schedule_overlap(values['start_time'], values['end_time'])
        if UnavailableSlot.objects.filter(overlap, faculty=faculty, date=values['date']).exists():
            return Response({'detail': 'This time is already blocked.'}, status=409)
        rows = DefenseSchedule.objects.filter(
            overlap, Q(stage='') | Q(stage=F('application__defense_type')),
            attempt=F('application__current_attempt'), is_active=True,
            status__in=['proposed', 'confirmed'], defense_date=values['date'],
        ).select_related('application')
        if any(faculty.pk in schedule_faculty_ids(row) for row in rows):
            return Response({'detail': 'An existing defense uses this time. Reschedule it first.'}, status=409)
        form.save(faculty=faculty)
        return Response(form.data, status=201)

    @transaction.atomic
    def delete(self, request, pk):
        faculty = owner(request.user)
        lock_booking_changes()
        get_object_or_404(UnavailableSlot, faculty=faculty, pk=pk).delete()
        return Response(status=204)
