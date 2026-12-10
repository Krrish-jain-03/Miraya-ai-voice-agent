"""D-075: a spoken field cue must not become part of the patient's name."""

import pytest

from evals.run import STRAY_NAME
from tools.actions import clean_name


@pytest.mark.parametrize(
    ("heard", "stored"),
    [
        ("Named, test patient", "test patient"),  # the noisy-line transcript that was booked as is
        ("Name Test Patient", "Test Patient"),
        ("my name is Ravi Kumar", "Ravi Kumar"),
        ("Name is: Asha Rao", "Asha Rao"),
        ("this is Meera", "Meera"),
        ("Asha Rao", "Asha Rao"),  # nothing to strip
        ("Nameer Khan", "Nameer Khan"),  # whole words only
        ("Naomi Named", "Naomi Named"),  # only a LEADING cue is removed
    ],
)
def test_a_leading_field_cue_is_removed_and_real_names_are_untouched(heard, stored):
    assert clean_name(heard) == stored


def test_a_cue_with_no_name_after_it_leaves_nothing_so_the_agent_asks():
    assert clean_name("name") == "" and clean_name("my name is") == ""


def test_the_grader_flags_a_cue_left_in_a_stored_name():
    assert STRAY_NAME.search("Named, test patient")
    assert not STRAY_NAME.search("Test Patient") and not STRAY_NAME.search("Nameer Khan")
