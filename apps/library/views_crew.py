"""
Crew availability API (capstone panel revision 8; rules in crew_schedule.py).

  GET  /api/crew-time-off/?crew=&from=&to=&cancelled=1   crew: their own · office: everyone's (filters optional)
  POST /api/crew-time-off/  {start, end, kind, part?, note, crew?, confirm_decline?, remove_from_jobs?}
         crew mark their own days, the office anyone's (crew = id). No approval step.
         part 'am' / 'pm' = a half day (start = end): only that half's one-day jobs clash; their any-time and
         multi-day jobs that day come back as heads_up (the office is told, nothing is declined).
         Open jobs on those days → 409 {conflicts} first. Crew then send confirm_decline: true (they decline those
         jobs); the office sends remove_from_jobs: true (take them off) or false (keep them on, e.g. a half day).
  POST /api/crew-time-off/:id/cancel/  {reason}   crew: their own · office: anyone's, with a reason they are told
  POST /api/crew-time-off/work-days/  {crew, work_days: [0-6]}   office: the weekdays someone normally works
"""
import datetime

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import activity, crew_schedule, notifications
from .models import CrewTimeOff, StaffProfile

KIND_TO_DECLINE = {'sick': 'sick'}   # every other kind of time off declines as "personal leave"


def _is_crew(user):
    return getattr(getattr(user, 'staff_profile', None), 'role', None) == 'FIELD_CREW'


def _is_office(request, view):
    from .views_api import IsOfficeAdmin
    return IsOfficeAdmin().has_permission(request, view)


def _name(user):
    return (user.get_full_name() or user.username) if user else ''


def time_off_data(entry):
    return {
        'id': entry.id, 'crew': entry.crew_id, 'crew_name': _name(entry.crew),
        'start': entry.start, 'end': entry.end, 'kind': entry.kind, 'kind_label': entry.get_kind_display(),
        'part': entry.part, 'part_label': entry.get_part_display(),
        'label': crew_schedule.off_label(entry), 'note': entry.note,
        'by_office': entry.created_by_id not in (None, entry.crew_id), 'created_by_name': _name(entry.created_by),
        'created_at': entry.created_at,
        'cancelled_at': entry.cancelled_at, 'cancel_reason': entry.cancel_reason, 'cancelled_by_name': _name(entry.cancelled_by),
    }


def _date(value):
    try:
        return datetime.date.fromisoformat(str(value or ''))
    except ValueError:
        return None


def _words(value, limit):
    return ' '.join(str(value or '').split())[:limit]


class CrewTimeOffViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def _allowed(self, request):
        return _is_crew(request.user) or _is_office(request, self)

    def list(self, request):
        if not self._allowed(request):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        qs = CrewTimeOff.objects.select_related('crew', 'created_by', 'cancelled_by')
        params = request.query_params
        if _is_crew(request.user):
            qs = qs.filter(crew=request.user)
        elif params.get('crew'):
            qs = qs.filter(crew_id=params['crew'])
        start, end = _date(params.get('from')), _date(params.get('to'))
        qs = qs.filter(end__gte=start or timezone.localdate())   # what's ahead, unless asked for older
        if end:
            qs = qs.filter(start__lte=end)
        if params.get('cancelled') != '1':
            qs = qs.filter(cancelled_at__isnull=True)
        return Response([time_off_data(e) for e in qs.order_by('start', 'id')[:200]])

    def create(self, request):
        if not self._allowed(request):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        by_office = not _is_crew(request.user)
        data = request.data
        if by_office:
            crew = User.objects.filter(pk=data.get('crew') or 0, staff_profile__role='FIELD_CREW', is_active=True).first()
            if crew is None:
                return Response({'crew': 'Pick a crew member.'}, status=status.HTTP_400_BAD_REQUEST)
        else:
            crew = request.user
        start, end = _date(data.get('start')), _date(data.get('end') or data.get('start'))
        if not start or not end:
            return Response({'start': 'Pick the first and last day.'}, status=status.HTTP_400_BAD_REQUEST)
        kind = str(data.get('kind') or '')
        if kind not in dict(CrewTimeOff.KIND_CHOICES):
            return Response({'kind': 'Pick why: leave, sick, day off, training or other.'}, status=status.HTTP_400_BAD_REQUEST)
        part = str(data.get('part') or '')
        if part not in dict(CrewTimeOff.PART_CHOICES):
            return Response({'part': 'Pick the whole day, the morning or the afternoon.'}, status=status.HTTP_400_BAD_REQUEST)
        note = _words(data.get('note'), 200)
        if kind == 'other' and not note:
            return Response({'note': 'Add a short note for "other".'}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            # One person's entries at a time, so two taps can't add the same days twice
            StaffProfile.objects.select_for_update().filter(user=crew).first()
            try:
                crew_schedule.check_time_off(crew, start, end, by_office, part=part)
            except crew_schedule.ScheduleError as e:
                return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)
            jobs, heads_up = crew_schedule.clashing_jobs(crew, start, end, part)
            conflicts = [crew_schedule.job_row(b) for b in jobs]
            decline = remove = False
            when = f'that {crew_schedule.PART_WORDS[part]}' if part else 'on those days'
            if jobs:
                n = f'{len(jobs)} job{"s" if len(jobs) > 1 else ""}'
                if by_office:
                    choice = data.get('remove_from_jobs')
                    if choice not in (True, False):
                        return Response({'error': f'{_name(crew)} has {n} {when}. Take them off, or keep them on?',
                                         'conflicts': conflicts}, status=status.HTTP_409_CONFLICT)
                    remove = choice
                else:
                    if data.get('confirm_decline') is not True:
                        return Response({'error': f'You have {n} {when}. Saving declines them, so the office '
                                                  'can send someone else.', 'conflicts': conflicts},
                                        status=status.HTTP_409_CONFLICT)
                    blocked = [b for b in jobs if crew_schedule.decline_error(b, crew)]
                    if blocked:
                        return Response({'error': crew_schedule.decline_error(blocked[0], crew), 'conflicts': conflicts},
                                        status=status.HTTP_400_BAD_REQUEST)
                    decline = True

            entry = CrewTimeOff.objects.create(crew=crew, start=start, end=end, kind=kind, part=part, note=note,
                                               created_by=request.user)
            declined, removed = [], []
            if decline:
                for b in jobs:
                    crew_schedule.decline_job(b, crew, KIND_TO_DECLINE.get(kind, 'leave'),
                                              f'Marked unavailable: {crew_schedule.off_label(entry)}', time_off=entry)
                    declined.append(b)
            if remove:
                for b in jobs:
                    b.assigned_crew.remove(crew)
                    removed.append(b)
            who = 'their own' if not by_office else f'by {_name(request.user)}'
            activity.record(request.user, 'work', 'crew_time_off',
                            f'{_name(crew)} marked unavailable ({who}): {crew_schedule.off_label(entry)}'
                            + (f'; declined {", ".join(f"#{b.id}" for b in declined)}' if declined else '')
                            + (f'; taken off {", ".join(f"#{b.id}" for b in removed)}' if removed else '')
                            + (f'; kept on {", ".join(f"#{b.id}" for b in jobs)}' if jobs and by_office and not remove else '')
                            + (f'; still on {", ".join(f"#{b.id}" for b in heads_up)} that day' if heads_up else ''),
                            link=notifications.STAFF_SCHEDULE, crew=crew.id, time_off=entry.id,
                            declined=[b.id for b in declined], removed=[b.id for b in removed])
            if by_office:
                notifications.time_off_set_by_office(entry, removed)
            else:
                notifications.crew_time_off(entry, declined, heads_up)
        return Response({**time_off_data(entry), 'declined': [b.id for b in declined], 'removed': [b.id for b in removed],
                         'kept': [b.id for b in jobs] if jobs and by_office and not remove else [],
                         'heads_up': [crew_schedule.job_row(b) for b in heads_up]},
                        status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        if not self._allowed(request):
            return Response({'error': 'Staff access required.'}, status=status.HTTP_403_FORBIDDEN)
        office = not _is_crew(request.user)
        with transaction.atomic():
            entry = CrewTimeOff.objects.select_for_update().select_related('crew').filter(pk=pk).first()
            if entry is None or (not office and entry.crew_id != request.user.id):
                return Response({'error': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
            if entry.cancelled_at:
                return Response(time_off_data(entry))   # already cancelled (a resend)
            if not office and entry.created_by_id not in (None, entry.crew_id):
                return Response({'error': 'The office marked these days. Ask them to change it.'},
                                status=status.HTTP_403_FORBIDDEN)
            if entry.end < timezone.localdate():
                return Response({'error': 'These days are already over.'}, status=status.HTTP_400_BAD_REQUEST)
            reason = _words(request.data.get('reason'), 200)
            if office and not reason:
                return Response({'reason': f'Say why: {_name(entry.crew)} is told.'}, status=status.HTTP_400_BAD_REQUEST)
            entry.cancelled_at, entry.cancelled_by, entry.cancel_reason = timezone.now(), request.user, reason
            entry.save(update_fields=['cancelled_at', 'cancelled_by', 'cancel_reason'])
            activity.record(request.user, 'work', 'crew_time_off_cancelled',
                            f'Cancelled {_name(entry.crew)}’s days off ({crew_schedule.off_label(entry)})'
                            + (f' — reason: {reason}' if reason else ''),
                            link=notifications.STAFF_SCHEDULE, crew=entry.crew_id, time_off=entry.id)
            if office and entry.crew_id != request.user.id:
                notifications.time_off_cancelled(entry, request.user)
        return Response(time_off_data(entry))

    @action(detail=False, methods=['post'], url_path='work-days')
    def work_days(self, request):
        if not _is_office(request, self):
            return Response({'error': 'Office access required.'}, status=status.HTTP_403_FORBIDDEN)
        profile = StaffProfile.objects.filter(user_id=request.data.get('crew') or 0, role='FIELD_CREW').first()
        if profile is None:
            return Response({'crew': 'Pick a crew member.'}, status=status.HTTP_400_BAD_REQUEST)
        days = request.data.get('work_days')
        if not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days):
            return Response({'work_days': 'Pick at least one work day.'}, status=status.HTTP_400_BAD_REQUEST)
        profile.work_days = sorted(set(days))
        profile.save(update_fields=['work_days'])
        activity.record(request.user, 'work', 'crew_work_days',
                        f'{_name(profile.user)} works {", ".join(crew_schedule.WEEKDAYS[d] for d in profile.work_days)}',
                        crew=profile.user_id, work_days=profile.work_days)
        return Response({'crew': profile.user_id, 'work_days': profile.work_days})
