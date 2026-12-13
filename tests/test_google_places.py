import json

from app.infrastructure.maps.google_places import parse


def _card(name, rating, reviews, pid):
    p = [None] * 79
    p[11] = name
    p[4] = [None] * 7 + [rating, reviews]
    p[9] = [None, None, 18.77, 98.95]
    p[13] = ["Pizza restaurant"]
    p[2] = ["219 Mu 5", "Chiang Mai"]
    p[78] = pid
    row = [None] * 15
    row[14] = p
    return row


def test_parse_reads_cards_and_dedups():
    body = [["q", [_card("Amataros", 4.8, 933, "ChIJabc"), [_card("Amataros", 4.8, 933, "ChIJabc")],
                   _card("Freely", 4.8, 408, None)]]]
    raw = ")]}'\n" + json.dumps(body)
    got = parse(raw)
    assert [p.name for p in got] == ["Amataros", "Freely"]
    a = got[0]
    assert (a.rating, a.reviews, a.lat, a.address) == (4.8, 933, 18.77, "219 Mu 5, Chiang Mai")
    assert a.link.endswith("query_place_id=ChIJabc")
    assert "query=18.77,98.95" in got[1].link


def test_parse_garbage_is_empty():
    assert parse(")]}'\nnot json") == []
