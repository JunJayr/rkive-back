"""Room inventory and private faculty blocks share the defense booking lock."""
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import ApplicationDefense, DefenseSchedule, DefenseVenue, UnavailableSlot
from .services import get_faculty_profile, has_role, is_admin, is_dean, log_audit
from .workflow_services import (
    _can_act_as_adviser_for_app, _normalize_venue, _schedule_overlap,
    is_department_head, lock_booking_changes, schedule_faculty_ids,
)


class Window(serializers.Serializer):
    date = serializers.DateField()
    start_time = serializers.TimeField(input_formats=['%H:%M'])
    end_time = serializers.TimeField(input_formats=['%H:%M'], required=False)
    application = serializers.IntegerField(min_value=1, required=False)

    def validate(self, data):
        if 'end_time' in data and data['end_time'] <= data['start_time']:
            raise serializers.ValidationError('End time must be after start time.')
        return data


class Block(Window):
    end_time = serializers.TimeField(input_formats=['%H:%M'])
    venue = serializers.IntegerField(min_value=1, required=False)


class Room(serializers.Serializer):
    name = serializers.CharField(max_length=120, required=False)
    capacity = serializers.IntegerField(min_value=1, max_value=100000, required=False)
    active = serializers.BooleanField(required=False)


def validated(schema, data):
    form = schema(data=data)
    form.is_valid(raise_exception=True)
    return form.validated_data


def reservations():
    return DefenseSchedule.objects.filter(
        Q(stage='') | Q(stage=F('application__defense_type')),
        attempt=F('application__current_attempt'), is_active=True, status__in=['proposed', 'confirmed'],
    )


def conflict(message):
    return Response({'detail': message}, status=409)


class VenueView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if not (is_admin(user) or is_dean(user) or is_department_head(user) or has_role(user, 'panel')):
            raise PermissionDenied()
        busy = set()
        if request.query_params.get('date'):
            values = validated(Window, request.query_params)
            overlap = _schedule_overlap(values['start_time'], values.get('end_time'))
            bookings = reservations().filter(overlap, defense_date=values['date'])
            if 'application' in values:
                app = get_object_or_404(ApplicationDefense, pk=values['application'])
                if not _can_act_as_adviser_for_app(user, app):
                    raise PermissionDenied()
                bookings = bookings.exclude(application=app)
            busy.update(map(_normalize_venue, bookings.values_list('venue_or_link', flat=True)))
            busy.update(UnavailableSlot.objects.filter(overlap, date=values['date'],
                        venue__isnull=False).values_list('venue__key', flat=True))
        return Response([{'id': r.pk, 'name': r.name, 'capacity': r.capacity, 'active': r.active,
                          'busy': r.key in busy} for r in DefenseVenue.objects.order_by('key')])

    @transaction.atomic
    def post(self, request, pk=None):
        if not is_admin(request.user):
            raise PermissionDenied()
        data = validated(Room, request.data)
        lock_booking_changes()
        if pk is None:
            if not data.get('name') or not data.get('capacity'):
                raise serializers.ValidationError('Enter a room name and capacity.')
            name = ' '.join(data['name'].split())
            key = _normalize_venue(name)
            if DefenseVenue.objects.filter(key=key).exists():
                return conflict('This venue already exists.')
            room = DefenseVenue.objects.create(name=name, key=key, capacity=data['capacity'])
        else:
            room = get_object_or_404(DefenseVenue, pk=pk)
            if room.active and data.get('active') is False:
                upcoming = reservations().filter(defense_date__gte=timezone.localdate())
                if any(_normalize_venue(v) == room.key for v in upcoming.values_list('venue_or_link', flat=True)):
                    return conflict('Move upcoming defenses before closing this room.')
            room.active = data.get('active', room.active)
            room.capacity = data.get('capacity', room.capacity)
            room.save()
        log_audit(request.user, 'venue.saved', room, summary=room.name, request=request)
        return Response({'id': room.pk})


def owned_blocks(user):
    if is_admin(user):
        return UnavailableSlot.objects.filter(venue__isnull=False)
    faculty = get_faculty_profile(user)
    if not faculty or not has_role(user, 'panel'):
        raise PermissionDenied()
    return UnavailableSlot.objects.filter(faculty=faculty)


class BlockView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        rows = owned_blocks(request.user).order_by('date', 'start_time')
        return Response([{'id': row.pk, 'venue': row.venue_id, 'date': row.date,
                          'start_time': row.start_time.strftime('%H:%M'),
                          'end_time': row.end_time.strftime('%H:%M')} for row in rows])

    @transaction.atomic
    def post(self, request):
        rows = owned_blocks(request.user)
        values = validated(Block, request.data)
        values.pop('application', None)
        if values['date'] < timezone.localdate():
            raise serializers.ValidationError({'date': 'Choose today or a future date.'})
        venue_id = values.pop('venue', None)
        admin = is_admin(request.user)
        if admin != bool(venue_id):
            raise PermissionDenied()
        lock_booking_changes()
        venue = get_object_or_404(DefenseVenue, pk=venue_id) if admin else None
        faculty = None if admin else get_faculty_profile(request.user)
        overlap = _schedule_overlap(values['start_time'], values['end_time'])
        if rows.filter(overlap, venue=venue, date=values['date']).exists():
            return conflict('This time is already blocked.')
        for row in reservations().filter(overlap, defense_date=values['date']).select_related('application'):
            if (venue and _normalize_venue(row.venue_or_link) == venue.key) or (
                    faculty and faculty.pk in schedule_faculty_ids(row)):
                return conflict('An existing defense uses this time. Reschedule it first.')
        slot = UnavailableSlot.objects.create(venue=venue, faculty=faculty, **values)
        if admin:
            log_audit(request.user, 'venue.blocked', slot, summary=venue.name, request=request)
        return Response({'id': slot.pk}, status=201)

    @transaction.atomic
    def delete(self, request, pk):
        rows = owned_blocks(request.user)
        lock_booking_changes()
        slot = get_object_or_404(rows, pk=pk)
        if slot.venue_id:
            log_audit(request.user, 'venue.unblocked', slot, summary=slot.venue.name, request=request)
        slot.delete()
        return Response(status=204)
