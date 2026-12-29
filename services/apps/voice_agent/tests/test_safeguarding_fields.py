"""A safeguarding concern travels with every kind of submission."""

from app.crm_sync import _safeguarding_fields


def test_no_concern_leaves_the_payload_alone():
    assert _safeguarding_fields({}) == {}


def test_the_classifier_flag_raises_it():
    fields = _safeguarding_fields({"flags": ["safeguarding_indicator"]})
    assert fields["safeguarding_concern"] is True


def test_named_flags_travel_normalised():
    fields = _safeguarding_fields({"safeguarding_flags": ["Domestic Abuse", "nonsense"]})
    assert fields == {"safeguarding_concern": True, "safeguarding_flags": ["domestic_abuse"]}
