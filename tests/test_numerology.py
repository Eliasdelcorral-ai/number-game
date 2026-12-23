from datetime import date

from app.numerology import (
    TeamNumbers,
    date_number,
    number_bullet,
    record_number,
    reduce_number,
    score_team,
)


def test_73_reduces_to_1_with_steps():
    r = reduce_number(73)
    assert r.value == 1
    assert r.steps == ("7+3=10", "1+0=1")
    assert r.explain() == "73 → 7+3=10 → 1+0=1"


def test_master_numbers_are_kept():
    assert reduce_number(29).value == 11
    assert reduce_number(11).value == 11
    assert reduce_number(22).value == 22
    assert reduce_number(33).value == 33
    assert reduce_number(499).value == 22  # 4+9+9=22, stop
    assert reduce_number(2929).value == 22  # 2+9+2+9=22
    assert reduce_number(44).value == 8  # 44 is not a master number


def test_single_digits_and_zero():
    for n in range(10):
        assert reduce_number(n).value == n


def test_date_and_record_numbers():
    assert date_number(date(2026, 12, 21)).value == 7  # 1+2+2+1+2+0+2+6 = 16 -> 7
    assert date_number(date(2026, 12, 19)).value == 5
    assert record_number(10, 4).value == 5
    assert record_number(1, 1).value == 11  # "11" is a master number


def test_number_bullet_house_style():
    assert number_bullet(73) == "Numerology: 7 (introspection) and 3 (creativity) reduce to 7+3=10, then 1+0=1 (leadership)."


def test_score_team_is_deterministic_and_fixed():
    nums = TeamNumbers(team="SEA", jerseys=[("QB", 14), ("WR", 11), ("RB", 23)], wins=8, losses=5, streak=2)
    a = score_team(nums, date(2026, 12, 19))
    b = score_team(nums, date(2026, 12, 19))
    assert a.raw == b.raw == 7  # 14->5 (+3), 11 master (+1), 23->5 (+3)
    assert a.lines == b.lines


def test_rules_11_name_life_path_and_zodiac():
    from app.numerology import life_path, name_number, zodiac, zodiac_harmony

    assert name_number("Los Angeles Lakers").value == 4
    assert life_path(date(1983, 12, 2)).value == 8
    # Chinese New Year 2026 was Feb 17: Feb 16 is still the Snake year.
    assert zodiac(date(2026, 2, 16)) == ("Wood", "Snake")
    assert zodiac(date(2026, 12, 22)) == ("Fire", "Horse")
    assert zodiac_harmony("Tiger", "Horse") and not zodiac_harmony("Rat", "Horse")


def test_rules_10_ignore_the_11_inputs():
    t = TeamNumbers("X", name="Los Angeles Lakers", births=[("A", date(1983, 12, 2))])
    d = date(2026, 12, 22)  # date number 8, Fire Horse year
    assert score_team(t, d).raw == 0
    r = score_team(t, d, "1.1")
    assert r.raw == 3 and "life path is 8" in r.lines[0]
