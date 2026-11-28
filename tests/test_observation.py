from rigsby_core.models.observation import MAX_PIXELS, Observation, fit_dimensions, resize_for_model
from tests.fakes import png, tree


def test_fit_dimensions_limits_pixels():
    w, h = fit_dimensions(1080, 2400)
    assert w * h <= MAX_PIXELS
    assert abs(w / h - 1080 / 2400) < 0.01
    assert fit_dimensions(400, 800) == (400, 800)


def test_resize_and_coordinate_round_trip():
    data, w, h = resize_for_model(png(1440, 3200))
    assert (w, h) == fit_dimensions(1440, 3200)
    obs = Observation(1440, 3200, data, w, h, None)
    x, y = obs.to_device(w // 2, h // 2)
    assert abs(x - 720) <= 2 and abs(y - 1600) <= 2
    assert obs.to_device(w * 10, -5) == (1439, 0)


def test_element_at_prefers_smallest_labelled():
    t = tree(
        {"index": 0, "class": "FrameLayout", "bounds": [0, 0, 1080, 2400], "clickable": True},
        {"index": 1, "class": "Button", "bounds": [100, 100, 500, 200], "text": "Pay now"},
    )
    assert t.element_at(200, 150).index == 1
    assert t.element_at(900, 900).index == 0
