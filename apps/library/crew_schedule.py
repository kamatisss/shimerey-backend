"""
Crew scheduling (capstone panel revisions 2, 3 and 8, phase S1): one answer to "what is this person's day?",
used by the dispatch calendar, the crew picker, assign_crew, the Reschedule check and the crew app.

A crew member's day is exactly one of:
  off       a CrewTimeOff covers it (leave, sick, day off, training)   → assigning is refused without a reason
  declined  they declined this job                                     → refused without a reason
  part      a half day off (morning or afternoon) on one of the job's days, and the job isn't fixed in that
            half: an any-time or multi-day job, or one in the other half → allowed, with a warning.
            A job fixed in the half they're off (a morning visit on a morning off) is "off", as above.
  full      their jobs that day take all their productive hours         → allowed, with a stronger warning (S2)
  busy      open jobs of theirs cover it                               → allowed, with a warning
  rest      not one of their work days (StaffProfile.work_days)        → allowed, with a warning
  free
A job covers every day from its scheduled date to the tracker's estimated end date (when one is set), so a
3-day install makes all three days busy. Open job = Pending, Preparing or Installing.

Hours (phase S2, after the project length of revision 4): a job's crew-hours (tracker.work_estimate, duration.py) are
split evenly across its assigned crew and its working days (Sundays and days blocked in Availability don't count).
A person's day is "full" once those hours reach the rate card's productive hours a day; assigning more on a day
says by how much it would go over. A job without an estimate still makes the day busy, with no hours.

A half day off (CrewTimeOff.part) is one date. A job's half comes from its preferred time (booking_part): morning
or afternoon, or none for any time. On a half day off they give half their productive hours.

Time off has no approval step: crew mark their own days, the office marks anyone's and may cancel an entry
with a reason. Declining takes the crew member off the job; a job left with no crew is back in "Needs crew".
"""
import datetime
import re

from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone

from .models import CrewTimeOff, JobDecline, ServiceBooking, StaffProfile, default_work_days

OPEN_JOB = ('Pending', 'Preparing', 'Installing')
MAX_SPAN_DAYS = 30            # a job longer than this is a data mistake: count its first 30 days
CREW_AHEAD_DAYS = 90          # crew mark days off at most this far ahead…
CREW_MAX_DAYS = 30            # …and at most this many days in one entry
OFFICE_AHEAD_DAYS = 365
OFFICE_MAX_DAYS = 90
LATE_DECLINE_DAYS = 1         # declining a visit today or tomorrow is "late": the office is alerted by push too
WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']
UNAVAILABLE = ('off', 'declined')
WARN = ('full', 'part', 'busy', 'rest')
PART_WORDS = {'am': 'morning', 'pm': 'afternoon'}


class ScheduleError(ValueError):
    """A request the rules refuse; the message is shown as is."""


def fmt_day(d):
    return f'{d:%a %b} {d.day}'


def fmt_range(start, end):
    if start == end:
        return fmt_day(start)
    if start.month == end.month:
        return f'{start:%b} {start.day}–{end.day}'
    return f'{start:%b} {start.day} – {end:%b} {end.day}'


def name_of(user):
    return user.get_full_name() or user.username


def days_between(start, end):
    return [start + datetime.timedelta(days=i) for i in range((end - start).days + 1)]


# ── Job spans ──

def span(booking):
    """(first day, last day) the job takes: scheduled date → estimated end date when it is later."""
    start = booking.scheduled_date
    if not start:
        return None, None
    try:
        end = booking.tracker.estimated_end_date
    except ObjectDoesNotExist:   # no project tracker yet
        end = None
    if not end or end < start:
        end = start
    return start, min(end, start + datetime.timedelta(days=MAX_SPAN_DAYS - 1))


def jobs_overlapping(qs, start, end):
    """The bookings in qs whose span touches [start, end] (spans need the tracker, so the end is checked here)."""
    rows = (qs.filter(scheduled_date__lte=end, scheduled_date__gte=start - datetime.timedelta(days=MAX_SPAN_DAYS))
            .select_related('tracker'))
    return [b for b in rows if span(b)[1] >= start]


# ── Days ──

def time_off_for(crew_ids, start, end):
    return list(CrewTimeOff.objects.filter(crew_id__in=crew_ids, cancelled_at__isnull=True,
                                           start__lte=end, end__gte=start))


def work_days_of(user):
    try:
        days = user.staff_profile.work_days
    except StaffProfile.DoesNotExist:
        days = None
    return set(days if isinstance(days, list) else default_work_days())


OFF_WORDS = {'leave': 'On leave', 'sick': 'Sick', 'day_off': 'Day off', 'training': 'Training', 'other': 'Unavailable'}


def off_label(entry):
    """'Sick Dec 9–10' · 'Day off Tue Dec 9 (morning)'"""
    half = f' ({PART_WORDS[entry.part]})' if entry.part in PART_WORDS else ''
    return f'{OFF_WORDS.get(entry.kind, "Unavailable")} {fmt_range(entry.start, entry.end)}{half}'


def booking_part(booking):
    """
    'am' / 'pm' for a visit fixed in the morning or the afternoon, '' for any time. Besides the choices
    (anytime / morning / afternoon) older bookings hold slots like '1:00 PM - 3:00 PM': read by their start.
    """
    t = str(getattr(booking, 'preferred_time', '') or '').strip().lower()
    if t in ('morning', 'afternoon'):
        return 'am' if t == 'morning' else 'pm'
    m = re.match(r'(\d{1,2})(?::\d{2})?\s*([ap])\.?m', t)
    if not m:
        return ''
    hour = int(m.group(1)) % 12 + (12 if m.group(2) == 'p' else 0)
    return 'am' if hour < 12 else 'pm'


def single_day(booking):
    a, b = span(booking)
    return a is not None and a == b


def half_blocks(part, booking):
    """A half day off rules this job out: it is one day, fixed in that same half."""
    return bool(part) and single_day(booking) and booking_part(booking) == part


def capacity(ps=None):
    """Productive crew-hours a person gives in a day (PricingSettings, the same unit as the work estimate)."""
    from .models import PricingSettings
    return float((ps or PricingSettings.current()).productive_hours_per_day)


def blocked_days(start, end):
    from .models import BlackoutDate
    return set(BlackoutDate.objects.filter(date__range=(start, end)).values_list('date', flat=True))


def working_days(start, end, blocked):
    """The days of a span the crew actually work: not Sundays, not blocked. Never empty."""
    days_ = [d for d in days_between(start, end) if d.weekday() != 6 and d not in blocked]
    return days_ or [start]


def job_load(job, blocked, crew_count=None):
    """(hours per person on each working day, those days) for a job with a work estimate, else (None, days)."""
    a, b = span(job)
    work = set(working_days(a, b, blocked))
    try:
        est = job.tracker.work_estimate
    except ObjectDoesNotExist:
        est = None
    hours = (est or {}).get('crew_hours')
    if not hours:
        return None, work
    crew = crew_count or len(job.assigned_crew.all()) or (est or {}).get('crew_count') or 1
    return float(hours) / crew / len(work), work


def days(crew, start, end, exclude=None):
    """
    {crew id: {date: {state, …}}} for the range, free days left out.
      off: kind, label, part ('' whole day · 'am' · 'pm'), time_off id, jobs · busy / full: jobs (ids), hours
      rest: nothing more
    `exclude` is a booking not to count (the one being assigned or moved).
    """
    crew = list(crew)
    ids = [u.id for u in crew]
    out = {u.id: {} for u in crew}
    cap = capacity()
    blocked = blocked_days(start - datetime.timedelta(days=MAX_SPAN_DAYS), end + datetime.timedelta(days=MAX_SPAN_DAYS))
    jobs = jobs_overlapping(ServiceBooking.objects.filter(assigned_crew__in=ids, status__in=OPEN_JOB).distinct()
                            .prefetch_related('assigned_crew'), start, end)
    for job in jobs:
        if exclude is not None and job.pk == exclude.pk:
            continue
        a, b = span(job)
        load, work = job_load(job, blocked)
        for d in days_between(max(a, start), min(b, end)):
            for member in job.assigned_crew.all():
                if member.id in out:
                    cell = out[member.id].setdefault(d, {'state': 'busy', 'jobs': [], 'hours': 0.0})
                    cell['jobs'].append(job.id)
                    if load and d in work:
                        cell['hours'] = round(cell['hours'] + load, 1)
    for cells in out.values():
        for cell in cells.values():
            if cell['hours'] >= cap - 0.05:
                cell['state'] = 'full'

    for u in crew:
        work = work_days_of(u)
        for d in days_between(start, end):
            if d.weekday() not in work and d not in out[u.id]:
                out[u.id][d] = {'state': 'rest'}
    for entry in time_off_for(ids, start, end):
        for d in days_between(max(entry.start, start), min(entry.end, end)):
            before = out[entry.crew_id].get(d, {})
            if entry.part and before.get('state') == 'off':
                if not before.get('part'):
                    continue   # already off the whole day
                # the morning and the afternoon both off: the whole day
                before.update(part='', label=f"{before['label']}; {off_label(entry)}")
                continue
            out[entry.crew_id][d] = {'state': 'off', 'kind': entry.kind, 'label': off_label(entry), 'part': entry.part,
                                     'time_off': entry.id, 'jobs': before.get('jobs', []), 'hours': before.get('hours', 0.0)}
    return out


def for_booking(booking, crew):
    """
    Each crew member's standing for this booking across its whole span:
      {id, name, state (worst of off / declined / full / part / busy / rest / free), reason, off: [labels],
       part: [labels of half days off that don't rule this job out], busy: [{date, jobs}], rest: [dates],
       declined: {reason, note, at} | None, assigned}
    """
    crew = list(crew)
    start, end = span(booking)
    if start is None:
        return [{'id': u.id, 'name': name_of(u), 'state': 'free', 'reason': '', 'off': [], 'part': [], 'busy': [], 'rest': [],
                 'declined': None, 'assigned': False} for u in crew]
    grid = days(crew, start, end, exclude=booking)
    cap = capacity()
    # This job's hours a day for each person if they're on it (crew = those on it now, plus them)
    from . import duration
    est = duration.estimate(booking)
    on_it = set(booking.assigned_crew.values_list('id', flat=True)) if booking.pk else set()
    work = set(working_days(start, end, blocked_days(start, end)))
    declines = {d.crew_id: d for d in JobDecline.objects.filter(booking=booking, crew__in=crew).order_by('created_at')}
    assigned = set(booking.assigned_crew.values_list('id', flat=True)) if booking.pk else set()
    rows = []
    for u in crew:
        cells = grid[u.id]
        # A half day off rules the job out only when the job is that one day, in that half (half_blocks)
        off = sorted({c['label'] for c in cells.values()
                      if c['state'] == 'off' and (not c.get('part') or half_blocks(c['part'], booking))})
        halves = {d: c for d, c in cells.items() if c['state'] == 'off' and c.get('part') and not half_blocks(c['part'], booking)}
        part = sorted({c['label'] for c in halves.values()})
        busy = [{'date': d, 'jobs': c['jobs'], 'hours': c.get('hours', 0.0)} for d, c in sorted(cells.items())
                if c['state'] in ('busy', 'full') or (d in halves and c.get('jobs'))]
        mine = (est['crew_hours'] / len(on_it | {u.id}) / len(work)) if est and est.get('crew_hours') else 0.0
        day_cap = lambda d: cap / 2 if d in halves else cap   # noqa: E731  half a day off, half the hours
        # The worst day if they take this job: their other jobs' hours plus their share of this one, against what
        # that day gives (days with booked hours, and half days off even with nothing else on them)
        load = {b['date']: b['hours'] for b in busy if b['hours']}
        over = max(((load.get(d, 0.0) + mine, d) for d in (set(load) | set(halves)) & work),
                   key=lambda x: x[0] / day_cap(x[1]), default=(0.0, None))
        too_much = bool(mine and over[1] and over[0] > day_cap(over[1]) + 0.05)
        would = (f'Would be {over[0]:.1f} h of {day_cap(over[1]):g} h' + ('' if start == end else f' on {fmt_day(over[1])}')
                 if too_much else '')
        rest = [d for d, c in sorted(cells.items()) if c['state'] == 'rest']
        dec = declines.get(u.id)
        if off:
            state, reason = 'off', '; '.join(off)
        elif dec:
            state, reason = 'declined', f'Declined {fmt_day(timezone.localtime(dec.created_at).date())}: {decline_words(dec)}'
        elif busy:
            n = len({j for b in busy for j in b['jobs']})
            booked = max(b['hours'] for b in busy)
            reason = (f'{n} other job{"s" if n > 1 else ""} '
                      + ('that day' if start == end else f'on {len(busy)} of the {len(days_between(start, end))} days')
                      + (f' ({booked:g} h)' if booked else ''))
            state = 'busy'
            if too_much:
                state = 'full'
                reason = (f'{would}: {n} other job{"s" if n > 1 else ""}'
                          + (f'; {halves[over[1]]["label"]}' if over[1] in halves else ''))
            elif part:
                state = 'part'
                reason = f'{_half_words(halves, booking)}; also {n} other job{"s" if n > 1 else ""}'
            elif booked >= cap - 0.05:
                state = 'full'
                reason = f'Fully booked ({booked:g} h of {cap:g} h)' + ('' if start == end else f' on {fmt_day(over[1] or busy[0]["date"])}')
        elif part:
            state, reason = ('full', f'{would}: {halves[over[1]]["label"]}') if too_much else ('part', _half_words(halves, booking))
        elif rest:
            state = 'rest'
            reason = 'Rest day' if len(rest) == 1 and start == end else f'Rest day: {", ".join(fmt_day(d) for d in rest)}'
        else:
            state, reason = 'free', 'Free' if start == end else 'Free every day of the job'
        rows.append({'id': u.id, 'name': name_of(u), 'state': state, 'reason': reason, 'off': off, 'part': part, 'busy': busy,
                     'rest': rest, 'assigned': u.id in assigned,
                     'declined': {'reason': dec.get_reason_display(), 'note': dec.note, 'at': dec.created_at} if dec else None})
    return rows


def _half_words(halves, booking):
    """Why a half day off is only a warning for this job: 'Morning off Tue Dec 9: this visit is in the afternoon'."""
    d = min(halves)
    c = halves[d]
    off = f'{PART_WORDS[c["part"]].capitalize()} off {fmt_day(d)}'
    if len(halves) > 1:
        off += f' and {len(halves) - 1} more half day{"s" if len(halves) > 2 else ""}'
    mine = booking_part(booking)
    if not single_day(booking):
        return f'{off}: they miss part of this job'
    if mine:
        return f'{off}: this visit is in the {PART_WORDS[mine]}'
    return f'{off}: book this visit for the {"afternoon" if c["part"] == "am" else "morning"}'


def decline_words(dec):
    return dec.get_reason_display().lower() + (f' ({dec.note})' if dec.note else '')


def active_crew():
    from django.contrib.auth.models import User
    return (User.objects.filter(staff_profile__role='FIELD_CREW', is_active=True).select_related('staff_profile')
            .order_by('first_name', 'username'))


# ── Time off ──

def check_time_off(crew, start, end, by_office, today=None, part=''):
    """Raise ScheduleError when this entry breaks the rules."""
    today = today or timezone.localdate()
    if end < start:
        raise ScheduleError('The last day can’t be before the first day.')
    if part and end != start:
        raise ScheduleError('A half day is one date. Pick the same first and last day, or the whole day.')
    if start < today:
        raise ScheduleError('Pick today or a later date.')
    ahead, longest = (OFFICE_AHEAD_DAYS, OFFICE_MAX_DAYS) if by_office else (CREW_AHEAD_DAYS, CREW_MAX_DAYS)
    if (end - today).days > ahead:
        raise ScheduleError(f'You can mark days up to {ahead} days ahead.')
    if (end - start).days + 1 > longest:
        raise ScheduleError(f'One entry can cover at most {longest} days. Add another for the rest.')
    clashes = CrewTimeOff.objects.filter(crew=crew, cancelled_at__isnull=True, start__lte=end, end__gte=start)
    # The morning and the afternoon of one day can be two entries; anything else overlapping is a repeat
    clash = next((c for c in clashes if not part or not c.part or c.part == part), None)
    if clash:
        raise ScheduleError(f'{"They are" if by_office else "You are"} already marked off: {off_label(clash)}.')


def clashing_jobs(crew, start, end, part=''):
    """
    (clashes, heads_up): their open jobs on any of these days. For a half day, only a one-day job in that half
    clashes (it is declined or taken off); an any-time or multi-day job that day is a heads-up for the office
    (set the time, or reassign), never declined; a visit in the other half is fine.
    """
    qs = ServiceBooking.objects.filter(assigned_crew=crew, status__in=OPEN_JOB).select_related('user')
    jobs = sorted(jobs_overlapping(qs, start, end), key=lambda b: (b.scheduled_date, b.id))
    if not part:
        return jobs, []
    clashes = [b for b in jobs if half_blocks(part, b)]
    # a one-day job with a fixed half that doesn't clash is in the other half: nothing to say
    heads_up = [b for b in jobs if b not in clashes and not (single_day(b) and booking_part(b))]
    return clashes, heads_up


def job_row(b):
    labels = dict(ServiceBooking.SERVICE_CHOICES)
    a, z = span(b)
    who = b.user.get_full_name() or b.user.username if b.user else ''
    return {'id': b.id, 'date': a, 'end': z, 'service_label': labels.get(b.service_type, b.service_type),
            'customer_name': who, 'status': b.status, 'when': fmt_range(a, z)}


# ── Declining ──

def decline_error(booking, user):
    """Why this crew member can't decline this job, or None."""
    from .field_work import is_clocked_in_to
    if not booking.assigned_crew.filter(pk=user.pk).exists():
        return 'You are not on this job.'
    if booking.status not in OPEN_JOB:
        return f'Booking #{booking.id} is {booking.status} and can no longer be declined.'
    if is_clocked_in_to(user, booking):
        return 'You are clocked in to this job. Clock out first, or use Report a problem.'
    return None


def is_late(booking, today=None):
    today = today or timezone.localdate()
    return bool(booking.scheduled_date) and booking.scheduled_date <= today + datetime.timedelta(days=LATE_DECLINE_DAYS)


def decline_job(booking, user, reason, note='', time_off=None, delay=''):
    """
    Take `user` off `booking` because they can't do it (inside a transaction, after decline_error said yes).
    Written to the project history and the activity log; the caller notifies the office.
    """
    from . import activity, notifications
    from .models import ProjectHistoryLog
    booking.assigned_crew.remove(user)
    dec = JobDecline.objects.create(booking=booking, crew=user, reason=reason, note=note[:300],
                                    late=is_late(booking), time_off=time_off)
    words = f'{name_of(user)} declined the job: {decline_words(dec)}{delay}'
    tracker = booking.tracker if _has_tracker(booking) else None
    if tracker:
        ProjectHistoryLog.objects.create(project=tracker, status_reached=tracker.status, trigger_user=user, remarks=words)
    activity.record(user, 'work', 'crew_declined', f'Booking #{booking.id}: {words}',
                    link=notifications.booking_office_path(booking.id), booking=booking.id, reason=reason, late=dec.late)
    return dec


def _has_tracker(booking):
    try:
        booking.tracker
    except ObjectDoesNotExist:
        return False
    return True
