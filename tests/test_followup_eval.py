"""The evaluation set is fixed and the confirmation is a real in-process POST."""


def test_fixed_labels_and_baseline_are_recomputable():
    from lungatlas.followup_eval import cases, compare, score

    fixtures = cases()
    assert len(fixtures) == len({x.name for x in fixtures})
    for case in fixtures:
        assert not (case.choices and case.answer)
        assert case.answer is None or case.answer in [r["key"] for r in case.rows]
        assert all(k in [r["key"] for r in case.rows] for k in case.choices)
    rows = compare()
    assert len(rows) == len(fixtures)
    assert all(r["new"] in ("答对", "正确澄清", "正确拒答") for r in rows)
    assert any(r["legacy"] == "错取" for r in rows)
    ambiguity = next(case for case in fixtures if len(case.choices) > 1)
    # Omitting a candidate or refusing everything must not score as a success.
    assert score(ambiguity, "clarify", ambiguity.choices[:1]) == "澄清不符"
    assert score(ambiguity, "blocked", ()) == "误拒答"


def test_doctor_selects_second_row_in_http_replay():
    from lungatlas.followup_demo import run

    data = run(2)
    assert [c["time"] for c in data["choices"]] == ["15:30", "09:15"]
    assert data["confirmed"]["answer"].endswith("sample-0915")
    assert data["repeat"] == 409
    assert data["counts"] == {"clarify": 1, "confirmed": 1, "invalidated": 1}
    assert run(1)["confirmed"]["answer"].endswith("sample-1530")


def test_wrong_record_and_missing_confirmation_are_distinct():
    from collections import Counter
    from lungatlas.followup_eval import compare

    rows = compare()
    assert Counter(r["legacy"] for r in rows) == {
        "答对": 3,
        "错取": 3,
        "未经确认直出": 4,
        "应拒未拒": 3,
        "正确拒答": 3,
    }
    assert Counter(r["new"] for r in rows) == {"答对": 6, "正确澄清": 4, "正确拒答": 6}
