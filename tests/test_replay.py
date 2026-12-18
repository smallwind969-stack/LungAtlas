from lungatlas.replay import run


def test_only_verified_text_reaches_an_authorized_client():
    responses = [row[1:] for row in run()]
    assert responses == [
        (200, 4, "blue"),
        (409, 0, ""),
        (403, 0, ""),
        (401, 0, ""),
        (204, 0, ""),
        (200, 4, "blue"),
    ]
