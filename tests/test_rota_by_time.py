"""The printed rota tells the front desk which talks share a shift."""

from gbtalks.models import RotaSettings


def test_numbers_only_the_talks_in_the_same_shift(client, make_recorder, make_talk):
    robin = make_recorder(name="Robin").name
    sam = make_recorder(name="Sam").name
    # Enter the second talk first. Other rows on the sheet can come between the
    # two talks, and the recorder can change venue without ending the shift.
    make_talk(title="Second", start="11:30", end="12:30", venue="Tent", recorder_name=robin)
    make_talk(title="First", recorder_name=robin, is_priority=True)
    make_talk(title="Elsewhere", start="10:30", end="11:30", recorder_name=sam)
    make_talk(title="Unassigned")
    make_talk(title="Also unassigned", start="11:30", end="12:30")
    make_talk(title="Later shift", start="16:00", end="17:00", recorder_name=robin)
    make_talk(title="Next day", day="Sunday", recorder_name=robin)

    page = client.get("/rota_by_time").get_data(as_text=True)
    rows = page.split("</tr>")

    assert "Talk 1 of 2" in next(row for row in rows if "First" in row)
    assert "Talk 2 of 2" in next(row for row in rows if "Second" in row)
    assert page.count('class="shift-position"') == 2


def test_uses_the_configured_shift_window_for_each_shift(client, make_recorder, make_talk):
    # The generator checks when a talk ends in the first shift, but when it
    # starts in later shifts. Both of these follow-on talks just fit.
    RotaSettings.set_value("shift_length", 4)
    name = make_recorder().name
    make_talk(start="09:00", end="10:00", recorder_name=name)
    make_talk(start="12:30", end="13:00", recorder_name=name)
    make_talk(start="15:00", end="16:00", recorder_name=name)
    make_talk(start="18:00", end="19:30", recorder_name=name)

    page = client.get("/rota_by_time").get_data(as_text=True)

    assert page.count("Talk 1 of 2") == 2
    assert page.count("Talk 2 of 2") == 2


def test_cancelled_talks_do_not_need_equipment(client, make_recorder, make_talk):
    name = make_recorder().name
    make_talk(recorder_name=name)
    make_talk(start="11:30", end="12:30", recorder_name=name, is_cancelled=True)

    page = client.get("/rota_by_time").get_data(as_text=True)

    assert 'class="shift-position"' not in page
