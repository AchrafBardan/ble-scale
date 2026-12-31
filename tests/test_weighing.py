from ble_scale.weighing import Collector


def result(weight, resistance=400):
    return {"weight_kg": weight, "body_r": resistance}


def live(c, *weights, at):
    out = []
    for i, w in enumerate(weights):
        out += c.add({"live_weight_kg": w}, at, 1, at + i * 0.2)
    return out


def brief(found):
    return [(w.weight, w.resistance, w.trusted) for w in found]


def new(known=()):
    return Collector(lambda identity: identity in known)


def test_queue_released_by_the_scale():
    # As captured: an undated old one, dated ones, then the current one undated.
    c = new()
    found = []
    for i, (w, r, t) in enumerate([(70.0, 409, None), (70.3, 437, 1e9 * 1.7), (71.7, 389, 1e9 * 1.7 + 90), (70.4, 347, None)]):
        found += c.add(result(w, r), t, 100 + i, 5.0)
    assert brief(found) == [(70.0, 409, False), (70.3, 437, True), (71.7, 389, True)]
    assert c.poll(6) == []
    assert brief(c.poll(9)) == [(70.4, 347, True)]
    assert c.finish() == []


def test_live_then_dated_result_gives_one_weighing():
    c = new()
    assert live(c, 30, 60, 70.1, 70.1, 70.1, at=100) == []
    assert brief(c.add(result(70.3), 1.7e9, 5, 104)) == [(70.3, 400, True)]
    assert c.poll(200) == [] and c.finish() == []


def test_settled_live_weight_is_the_fallback():
    c = new()
    live(c, 50, 70.1, 70.2, 70.1, at=100)
    assert c.poll(105) == []
    assert brief(c.poll(115)) == [(70.1, None, True)]
    assert c.finish() == []


def test_unsettled_live_weight_is_ignored():
    c = new()
    live(c, 20, 50, 70, at=100)
    assert c.finish() == []


def test_stepping_on_twice_gives_two_weighings():
    c = new()
    live(c, 70, 70, 70, at=100)
    assert brief(live(c, 75, 75, 75, at=110)) == [(70, None, True)]
    assert brief(c.finish()) == [(75, None, True)]


def test_undated_result_that_contradicts_the_live_weight():
    c = new()
    live(c, 75, 75, 75, at=100)
    c.add(result(70.0), None, 5, 101)
    assert brief(c.finish()) == [(70.0, 400, False), (75, None, True)]


def test_resent_result_is_ignored():
    c = new({"s5:70.0:400"})
    assert c.add(result(70.0), None, 5, 1) == [] and c.finish() == []
