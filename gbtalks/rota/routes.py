from collections import defaultdict
from datetime import datetime, timedelta

from flask import current_app as app
from flask import (
    flash,
    render_template,
    request,
)
from flask_login import current_user
from sqlalchemy.orm import joinedload

from gbtalks.models import Recorder, RotaSettings, Talk, db

from . import rota_blueprint


def talk_would_clash(recorder, talk, settings_cache=None):
    # A talk clashes if it starts while the recorder is currently recording, or within the configured gap
    minimum_time_between_talks = settings_cache['minimum_time_between_talks'] if settings_cache else RotaSettings.get_value('minimum_time_between_talks', 20)

# Examples:
# Recorder has existing talk at 16:00. Candidate talk is at 17:00.
# First condition:
# Candidate talk clashes because:
# * It starts after 16:00
# AND
# * It starts before 17:20 (assuming a 1h talk)
#
# Second condition:
# Candidate talk clashes because:
# * It ends after 16:00
# AND
# * It ends before 17:20 (assuming a 1h talk)
#
# A talk at 17:30 would not clash.
#

    for existing_talk in recorder.talks:
        if existing_talk.start_time <= talk.start_time <= (
            existing_talk.end_time + timedelta(minutes=minimum_time_between_talks)
        ) or existing_talk.start_time <= talk.end_time <= (
            existing_talk.end_time + timedelta(minutes=minimum_time_between_talks)
        ):
            return True

    return False


def recorder_is_maxed_out_for_day(recorder, talk, settings_cache=None):
    # Maximum talks per day = max shifts per day * max talks per shift
    max_talks_per_shift = settings_cache['max_talks_per_shift'] if settings_cache else RotaSettings.get_value('max_talks_per_shift', 2)
    candidates_max_talks = recorder.max_shifts_per_day * max_talks_per_shift
    candidates_talks_on_this_day = 0
    for candidates_talk in recorder.talks:
        if candidates_talk.start_time.day == talk.start_time.day:
            candidates_talks_on_this_day += 1

    if candidates_talks_on_this_day >= candidates_max_talks:
        return True
    else:
        return False


def _fits_shift_window(talk, start, shift_length, *, first_shift):
    """Use the same cut-offs when assigning talks and printing the rota.

    The first shift uses the actual end of the talk. Later shifts allow an
    hour for the talk, so the cut-off is for its start instead.
    """
    if first_shift:
        return talk.end_time <= start + timedelta(hours=shift_length)
    return start <= talk.start_time <= start + timedelta(hours=shift_length - 1)


def talk_would_break_shift_pattern(recorder, candidate_talk, settings_cache=None):
    # make sure that if this talk is assigned, we don't violate any of the shift rules
    # - prepare the list of talks that would result if this talk were allocated
    # - check that there are no more shift_length groups containing talks than the candidate is allowed shifts
    # - check that the shift groups are more than break_between_shifts apart

    shift_length = settings_cache['shift_length'] if settings_cache else RotaSettings.get_value('shift_length', 3)
    break_between_shifts = settings_cache['break_between_shifts'] if settings_cache else RotaSettings.get_value('break_between_shifts', 2)

    # Make a list of what the candidate's day would look like if the talk was assigned
    talks_on_this_day_if_talk_assigned = []
    for talk in Talk.query.filter(
        Talk.recorded_by == recorder,
        Talk.start_time
        > datetime(
            candidate_talk.start_time.year,
            candidate_talk.start_time.month,
            candidate_talk.start_time.day,
            0,
            0,
            0,
        ),
        Talk.start_time
        < datetime(
            candidate_talk.start_time.year,
            candidate_talk.start_time.month,
            candidate_talk.start_time.day,
            23,
            59,
            59,
        ),
    ):
        talks_on_this_day_if_talk_assigned.append(talk)

    talks_on_this_day_if_talk_assigned.append(candidate_talk)
    talks_on_this_day_if_talk_assigned.sort(key=lambda x: x.start_time)

    first_start = talks_on_this_day_if_talk_assigned[0].start_time
    talks_in_first_shift = []
    for talk in talks_on_this_day_if_talk_assigned:
        if _fits_shift_window(talk, first_start, shift_length, first_shift=True):
            talks_in_first_shift.append(talk)

    # Build shifts dynamically based on max_shifts_per_day_limit
    max_shifts_per_day_limit = settings_cache['max_shifts_per_day_limit'] if settings_cache else RotaSettings.get_value('max_shifts_per_day_limit', 2)
    max_allowed_shifts = min(recorder.max_shifts_per_day, max_shifts_per_day_limit)

    all_shifts = [talks_in_first_shift]
    remaining_talks = talks_on_this_day_if_talk_assigned[len(talks_in_first_shift):]

    # Build additional shifts up to the maximum allowed
    for _shift_num in range(2, max_allowed_shifts + 1):
        if not remaining_talks:
            break

        # Find the start time for this shift (first remaining talk)
        shift_start_time = remaining_talks[0].start_time

        # Check if this shift starts with adequate break after previous shift
        previous_shift = all_shifts[-1]
        if previous_shift and shift_start_time < previous_shift[-1].end_time + timedelta(hours=break_between_shifts):
            return True  # Violates break rules

        # Collect talks for this shift
        current_shift = []
        for talk in remaining_talks[:]:  # Copy list to avoid modification during iteration
            if _fits_shift_window(talk, shift_start_time, shift_length, first_shift=False):
                current_shift.append(talk)
                remaining_talks.remove(talk)

        if current_shift:
            all_shifts.append(current_shift)
        else:
            break

    # Check if all talks are accounted for in shifts
    total_talks_in_shifts = sum(len(shift) for shift in all_shifts)
    if len(talks_on_this_day_if_talk_assigned) == total_talks_in_shifts:
        return False  # All talks fit within shift rules
    else:
        return True  # Some talks don't fit, violates rules


def assign_talk_to_recorder(recorder, talk):
    recorder.talks.append(talk)
    recorder.talks.sort(key=lambda x: x.start_time)

    db.session.add(talk)
    db.session.add(recorder)
    db.session.commit()
    db.session.flush()


def clear_rota():
    for talk in Talk.query.all():
        talk.recorded_by = None
        db.session.add(talk)

    db.session.commit()
    db.session.flush()


def find_recorder_for_talk(talk, settings_cache=None):
    # Eager load recorder talks to avoid N+1 queries
    recorders = Recorder.query.options(joinedload(Recorder.talks)).all()

    # Sort recorders once by current talk count, then maintain order by removing candidates
    recorders.sort(key=lambda x: len(x.talks))

    candidate_recorder = None
    while talk.recorded_by is None and len(recorders)>0:
        # Pick the recorder with fewest talks first, consider them a candidate
        candidate_recorder = recorders.pop(0)

        # Check time constraints first (applies to all recorders, regardless of existing talks)
        # Move on if talk starts before recorder's earliest start time
        if candidate_recorder.earliest_start_time and talk.start_time.time() < candidate_recorder.earliest_start_time:
            continue

        # Move on if talk ends after recorder's latest end time
        if candidate_recorder.latest_end_time and talk.end_time.time() > candidate_recorder.latest_end_time:
            continue

        # Do some checks that only make sense if the recorder already has some talks assigned
        if candidate_recorder.talks:
            candidate_recorders_last_talk = candidate_recorder.talks[-1]

            # Move on if the recorder is currently recording
            if talk_would_clash(candidate_recorder, talk, settings_cache):
                continue

            # Move on if the talk starts less than the required break after the recorders' last talk ended
            break_between_shifts = settings_cache['break_between_shifts'] if settings_cache else RotaSettings.get_value('break_between_shifts', 2)
            if talk.start_time < candidate_recorders_last_talk.end_time + timedelta(
                hours=break_between_shifts
            ):
                continue

            # Move on if this talk would result in the recorder doing too many talks in one day
            if recorder_is_maxed_out_for_day(candidate_recorder, talk, settings_cache):
                continue

            # Move on if this talk doens't fit within the shift pattern
            if talk_would_break_shift_pattern(candidate_recorder, talk, settings_cache):
                continue

        # If we've got this far, we're ok to assign the talk to the candidate recorder
        assign_talk_to_recorder(candidate_recorder, talk)

    # Only report a recorder if the talk was actually assigned to one. Returning
    # the last candidate considered would report success after every candidate
    # had been rejected, and callers use this result to assign follow-on talks.
    if talk.recorded_by is None:
        return None

    return candidate_recorder


@rota_blueprint.route("/rota", methods=["GET", "POST"])
def rota():
    """Define a rota"""

    # Initialize cache as None for GET requests
    rota_settings_cache = None

    if request.method == "POST":
        # Regenerating the rota clears every existing recorder assignment, so it
        # is restricted to team leaders. The read-only rota views below stay open
        # so recorders can check their own shifts without signing in.
        if (
            not current_user.is_authenticated
            or current_user.email not in app.config["TEAM_LEADERS_EMAILS"]
        ):
            return app.login_manager.unauthorized()

        # If we've been asked to make a new rota, clear out the old one
        clear_rota()

        # Cache all RotaSettings at the start to avoid repeated database lookups
        rota_settings_cache = {
            'minimum_time_between_talks': RotaSettings.get_value('minimum_time_between_talks', 20),
            'max_talks_per_shift': RotaSettings.get_value('max_talks_per_shift', 2),
            'shift_length': RotaSettings.get_value('shift_length', 3),
            'break_between_shifts': RotaSettings.get_value('break_between_shifts', 2),
            'max_shifts_per_day_limit': RotaSettings.get_value('max_shifts_per_day_limit', 2),
            'same_venue_assignment_window': RotaSettings.get_value('same_venue_assignment_window', 3),
            'additional_talk_search_window': RotaSettings.get_value('additional_talk_search_window', 1),
            'additional_talk_minimum_gap': RotaSettings.get_value('additional_talk_minimum_gap', 20),
        }

    talks = Talk.query.filter(Talk.is_priority.is_(True)).order_by(Talk.start_time)

    for talk in talks:
        app.logger.error("Finding a recorder for priority talk " + str(talk.id))

        # Move on if this talk is already being recorded
        if talk.recorder_name is not None:
            continue

        # Move on if the talk has been externally rota-ed in some way
        if talk.is_rotaed is not True:
            continue

        # If we've got this far, find a recorder for the talk
        assigned_recorder = find_recorder_for_talk(talk, rota_settings_cache)

        if assigned_recorder is not None:
            # If there are any other talks in the same venue starting within the configured window, assign them to the same recorder
            same_venue_assignment_window = rota_settings_cache['same_venue_assignment_window'] if rota_settings_cache else RotaSettings.get_value('same_venue_assignment_window', 3)
            for future_talk in Talk.query.filter(
                Talk.start_time > talk.end_time,
                Talk.start_time <= talk.start_time + timedelta(hours=same_venue_assignment_window - 1),
                Talk.venue == talk.venue,
                Talk.is_priority.is_(True),
            ).order_by(Talk.start_time):
                if (
                    future_talk.start_time
                    < talk.start_time + timedelta(hours=same_venue_assignment_window - 1)
                    and talk_would_break_shift_pattern(assigned_recorder, future_talk, rota_settings_cache)
                    is False
                    and talk_would_clash(assigned_recorder, future_talk, rota_settings_cache) is False
                ):
                    assign_talk_to_recorder(assigned_recorder, future_talk)

    additional_talks = Talk.query.filter(Talk.is_priority.is_(False)).order_by(
        Talk.start_time
    )

    for talk in additional_talks:
        app.logger.error("Finding a recorder for additional talk " + str(talk.id))

        # Move on if this talk is already being recorded
        if talk.recorder_name is not None:
            continue

        # Move on if the talk isn't to be rota-ed
        if talk.is_rotaed is not True:
            continue

        # If we've got this far, find a recorder for the talk
        assigned_recorder = find_recorder_for_talk(talk, rota_settings_cache)

        # If there is an unallocated talk starting after minimum gap within search window, and assigning it wouldn't exceed shift limits, assign it
        if assigned_recorder is not None:
            additional_talk_search_window = rota_settings_cache['additional_talk_search_window'] if rota_settings_cache else RotaSettings.get_value('additional_talk_search_window', 1)
            additional_talk_minimum_gap = rota_settings_cache['additional_talk_minimum_gap'] if rota_settings_cache else RotaSettings.get_value('additional_talk_minimum_gap', 20)
            for future_talk in (
                Talk.query.filter(
                    Talk.start_time > talk.end_time,
                    Talk.start_time <= talk.end_time + timedelta(hours=additional_talk_search_window),
                    # recorded_by is a relationship, not a column: comparing it
                    # to None is the supported way to test for "unassigned".
                    Talk.recorded_by == None,  # noqa: E711
                )
                .order_by(Talk.start_time)
                .all()
            ):
                if (
                    future_talk.start_time < talk.end_time + timedelta(hours=additional_talk_search_window)
                    and future_talk.start_time > talk.end_time + timedelta(minutes=additional_talk_minimum_gap)
                    and talk_would_break_shift_pattern(assigned_recorder, future_talk, rota_settings_cache)
                    is False
                    and talk_would_clash(assigned_recorder, future_talk, rota_settings_cache) is False
                ):
                    assign_talk_to_recorder(assigned_recorder, future_talk)

    # Add completion message if this was a POST request (rota generation)
    if request.method == "POST":
        # Talk.recorded_by is a relationship, so != None is the supported test.
        priority_talks_count = Talk.query.filter(Talk.is_priority.is_(True)).count()
        assigned_priority_talks = Talk.query.filter(
            Talk.is_priority.is_(True), Talk.recorded_by != None  # noqa: E711
        ).count()

        additional_talks_count = Talk.query.filter(Talk.is_priority.is_(False)).count()
        assigned_additional_talks = Talk.query.filter(
            Talk.is_priority.is_(False), Talk.recorded_by != None  # noqa: E711
        ).count()

        # Check if all talks were allocated
        unallocated_priority = priority_talks_count - assigned_priority_talks
        unallocated_additional = additional_talks_count - assigned_additional_talks

        base_message = f"Rota generation completed! Assigned {assigned_priority_talks}/{priority_talks_count} priority talks and {assigned_additional_talks}/{additional_talks_count} additional talks."

        if unallocated_priority > 0 or unallocated_additional > 0:
            warning_parts = []
            if unallocated_priority > 0:
                warning_parts.append(f"{unallocated_priority} priority talk{'s' if unallocated_priority != 1 else ''}")
            if unallocated_additional > 0:
                warning_parts.append(f"{unallocated_additional} additional talk{'s' if unallocated_additional != 1 else ''}")

            warning_message = f" WARNING: {' and '.join(warning_parts)} could not be allocated - check recorder availability and rota settings."
            flash(base_message + warning_message, "warning")
        else:
            flash(base_message + " All talks successfully allocated!", "success")

    return render_template("rota.html")


@rota_blueprint.route("/rota_by_venue", methods=["GET"])
def rota_by_venue():
    """Print the rota by venue"""

    days = [t.day for t in Talk.query.order_by(Talk.start_time).group_by(Talk.day).distinct()]
    talks = {}
    times = {}
    venues = {}

    for day in days:
        talks[day] = Talk.query.where(Talk.day == day).order_by(Talk.start_time)
        venues[day] = [t.venue for t in Talk.query.where(Talk.day==day).order_by(Talk.venue).group_by(Talk.venue).distinct()]
        times[day] = [t.start_time for t in Talk.query.where(Talk.day==day).order_by(Talk.start_time).group_by(Talk.start_time).distinct()]

    return render_template("rota_by_venue.html", talks=talks, times=times, venues=venues, days=days)


def _shift_positions(talks, shift_length):
    """Number the talks in each multi-talk shift, given the rota in time order."""
    by_recorder_day = defaultdict(list)
    for talk in talks:
        if not talk.recorder_name or talk.is_cancelled:
            continue

        shifts = by_recorder_day[talk.recorder_name, talk.start_time.date()]
        if not shifts or not _fits_shift_window(
            talk, shifts[-1][0].start_time, shift_length, first_shift=len(shifts) == 1
        ):
            shifts.append([])
        shifts[-1].append(talk)

    positions = {}
    for shifts in by_recorder_day.values():
        for shift in shifts:
            if len(shift) > 1:
                for number, talk in enumerate(shift, start=1):
                    positions[talk.id] = (number, len(shift))
    return positions


@rota_blueprint.route("/rota_by_time", methods=["GET"])
def rota_by_time():
    """Print the rota by time"""

    talks = Talk.query.order_by(Talk.start_time).all()
    shift_length = RotaSettings.get_value("shift_length", 3)
    return render_template(
        "rota_by_time.html", talks=talks, shift_positions=_shift_positions(talks, shift_length)
    )


@rota_blueprint.route("/rota_by_recorder", methods=["GET"])
def rota_by_recorder():
    """Print the rota by recorder - times down the left, recorders across the top"""

    # Get all talks ordered by time
    talks = Talk.query.order_by(Talk.start_time).all()

    # Get all recorders who have talks assigned
    recorders = Recorder.query.filter(Recorder.talks.any()).order_by(Recorder.name).all()

    # Get unique days
    days = []
    for talk in talks:
        if talk.day not in days:
            days.append(talk.day)

    # Create data structure organized by day
    rota_data = {}

    for day in days:
        # Get talks for this day
        day_talks = [t for t in talks if t.day == day]

        if not day_talks:
            continue

        # Get all unique start and end times for this day
        all_times = set()
        for talk in day_talks:
            all_times.add(talk.start_time)
            all_times.add(talk.end_time)

        # Sort all times to create our time slots
        sorted_times = sorted(all_times)

        rota_data[day] = {
            'times': sorted_times,
            'grid': {}
        }

        # Initialize grid for each time slot
        for time_slot in sorted_times:
            rota_data[day]['grid'][time_slot] = {recorder.name: None for recorder in recorders}

        # For each time slot, check which talks are active (started but not yet ended)
        for time_slot in sorted_times:
            for talk in day_talks:
                if talk.recorded_by and talk.start_time <= time_slot < talk.end_time:
                    # This talk is active at this time slot
                    rota_data[day]['grid'][time_slot][talk.recorded_by.name] = {
                        'talk_id': talk.id,
                        'start_time': talk.start_time,
                        'end_time': talk.end_time,
                        'is_priority': talk.is_priority,
                        'is_start': time_slot == talk.start_time,
                        'is_end': time_slot == talk.end_time
                    }

    return render_template("rota_by_recorder.html", rota_data=rota_data, recorders=recorders, days=days)
