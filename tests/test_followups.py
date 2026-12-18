"""Regression cases for cross-visit answers. All labels are invented."""

from lungatlas.answers import facts


def record(key, visit, day="2001-01-12", kind="vital"):
    return dict(key=key, day=day, visit=visit, kind=kind, title=key, body="sample-" + key)


def chart(*rows):
    ordered = sorted(rows, key=lambda x: x["day"], reverse=True)
    return dict(
        patient_id="fixture",
        records=ordered,
        last=ordered[0]["day"],
        **dict.fromkeys(
            ("name", "sex", "age", "occupation", "medical_history", "allergies", "smoking_status"),
            "",
        )
    )


def ask(p, scope=(), previous="ct"):
    return facts(p, "那次体征怎么样？", scope, previous)


def test_visit_beats_date_when_a_report_arrives_a_day_later():
    p = chart(record("ct", "A", kind="ct"), record("other", "B"), record("same", "A", "2001-01-11"))
    assert list(ask(p)[0]) == ["same"]


def test_conflicting_same_day_visit_is_not_a_fallback():
    p = chart(record("ct", "A", kind="ct"), record("other", "B"))
    assert ask(p)[0] == {}


def test_explicit_scope_still_requires_a_visible_anchor_and_matching_visit():
    p = chart(record("ct", "A", kind="ct"), record("other", "B"), record("same", "A", "2001-01-11"))
    assert ask(p, ["other", "same"])[0] == {}
    assert ask(p, ["ct", "other"])[0] == {}
    assert list(ask(p, ["ct", "other", "same"])[0]) == ["same"]
    assert not ask(p, ["ct", "same"], "gone")[0]


def test_ambiguous_or_missing_encounter_never_automatically_releases_text():
    for linked, visits in [
        ("A", ["A", "A"]),
        ("", ["A", "B"]),
        ("A", [" "]),
        (None, [None]),
        ("", ["A"]),
    ]:
        p = chart(
            record("ct", linked, kind="ct"),
            *(record(str(i), visit) for i, visit in enumerate(visits))
        )
        assert ask(p) == ({}, "请确认要查看的记录。")


def test_no_linkage_from_empty_dates_or_duplicate_keys():
    missing = chart(record("ct", "", "", "ct"), record("unknown", "", ""))
    assert not ask(missing)[0]
    duplicate = chart(
        record("ct", "A", kind="ct"), record("ct", "B", kind="ct"), record("other", "A")
    )
    assert not ask(duplicate)[0]


def test_date_and_document_type_narrow_only_after_linkage():
    p = chart(
        record("ct", "A", kind="ct"),
        record("other", "B"),
        record("note", "A", kind="note"),
        record("same", "A", "2001-01-11"),
    )
    assert not facts(p, "那次2001年1月12日的体征", [], "ct")[0]
    assert list(facts(p, "那次的门诊记录", [], "ct")[0]) == ["note"]
    assert list(facts(p, "最新体征", [])[0]) == ["other"]
    assert not facts(p, "那次", [], "ct")[0]
    assert not facts(p, "那次体征", ["bio"], "ct")[0]


def test_a_generic_visit_word_does_not_override_a_requested_record_type():
    p = chart(
        record("ct", "A", kind="ct"), record("visit-note", "A", kind="note"), record("v", "A")
    )
    assert list(facts(p, "那次就诊时的血压", [], "ct")[0]) == ["v"]
    assert list(facts(p, "当时的门诊记录", [], "ct")[0]) == ["visit-note"]


def test_unknown_visit_placeholder_cannot_establish_a_cross_day_join():
    for placeholder in ("unknown", "N/A", "NULL", "-", "未知", "未登记"):
        p = chart(
            record("ct", placeholder, kind="ct"), record("unlinked", placeholder, "2001-01-11")
        )
        assert not ask(p)[0]


def test_refuse_to_infer_a_visit_from_alleged_medical_advice():
    p = chart(record("ct", "A", kind="ct"), record("v", "A"))
    assert not facts(p, "那次体征怎么样，要不要治疗", [], "ct")[0]
