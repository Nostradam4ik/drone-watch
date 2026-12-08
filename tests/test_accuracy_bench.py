"""Стенд точності: теоретична межа з карти точності проти реальної похибки повного конвеєра (симуляція + трекер)."""
from dronewatch.fusion.accuracy_bench import bench, summarize


def run(name):
    return summarize([bench(name, s) for s in (1, 2)])


def test_bound_is_honest_for_ideal_sensors():
    """Без систематичних похибок межа одного скану не оптимістична: трекер, що усереднює в часі, не гірший за неї."""
    r = run("рій, ідеальні датчики")
    assert r["h_ratio"] < 1.0 and r["v_ratio"] < 1.0
    assert r["within_2sigma_h"] > 0.95


def test_uncalibrated_bias_is_what_pushes_the_error_over_the_bound():
    """Зсув радара (8 м по дальності, 1° по азимуту) карта точності не бачить: реальна похибка вища за межу, а еталонний політ
    повертає її під межу. Тобто карта чесна лише для відкаліброваних датчиків."""
    biased = run("рій, + компенсація затримок")
    calibrated = run("рій, + еталонний політ")
    assert biased["h_ratio"] > 1.2
    assert calibrated["h_ratio"] < 1.0
    assert calibrated["h_actual"] < 0.6 * biased["h_actual"]
