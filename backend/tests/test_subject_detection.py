"""Warn when a cutout is empty or shredded instead of returning a broken PNG.

Thresholds come from a measured 10-image corpus, not intuition: scenery
(fjord, mountain valley, aerial orchard, beach, railway tracks) kept
0.0-0.7% of the frame, while the smallest real subject kept 13.8%.
"""
import pytest

from bg_engines import (
    NO_SUBJECT_WARNING,
    _MAX_SUBJECT_FRAGMENTS,
    _MIN_SUBJECT_COVERAGE,
    subject_quality_warning,
)

# Measured coverage, from the corpus run. Scenery first, real subjects second.
SCENERY = [0.0000, 0.0001, 0.0007, 0.0012, 0.0070]
SUBJECTS = [0.138, 0.391, 0.409, 0.432]


@pytest.mark.parametrize("coverage", SCENERY)
def test_scenery_is_reported_as_having_no_subject(coverage):
    assert subject_quality_warning(coverage, 1) == NO_SUBJECT_WARNING


@pytest.mark.parametrize("coverage", SUBJECTS)
def test_real_subjects_are_never_warned_about(coverage):
    assert subject_quality_warning(coverage, 1) is None


def test_threshold_sits_in_the_measured_gap():
    """The gap between scenery and subjects is wide; guard both margins."""
    assert max(SCENERY) < _MIN_SUBJECT_COVERAGE < min(SUBJECTS)


def test_coverage_exactly_at_the_threshold_is_treated_as_a_subject():
    assert subject_quality_warning(_MIN_SUBJECT_COVERAGE, 1) is None


def test_shredded_subject_is_reported_separately():
    msg = subject_quality_warning(0.40, _MAX_SUBJECT_FRAGMENTS + 1)
    assert msg is not None
    assert msg != NO_SUBJECT_WARNING
    assert str(_MAX_SUBJECT_FRAGMENTS + 1) in msg


def test_fragment_count_at_the_limit_is_allowed():
    assert subject_quality_warning(0.40, _MAX_SUBJECT_FRAGMENTS) is None


def test_absent_subject_outranks_a_high_fragment_count():
    """A landscape shatters into many pieces; the useful message is still 'no subject'."""
    assert subject_quality_warning(0.0, 57) == NO_SUBJECT_WARNING


def test_group_photos_are_not_flagged_as_shredded():
    """score_result allows 8 pieces for groups; the warning bar must sit above that."""
    assert _MAX_SUBJECT_FRAGMENTS > 8
