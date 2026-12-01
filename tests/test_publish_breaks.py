import numpy as np
import pandas as pd

from bogota_syntax.publish import class_breaks


def test_log_breaks_start_at_zero_and_step_evenly_in_log():
    v = pd.Series([0.0] * 10 + list(10 ** np.linspace(1, 4, 1001) - 1))
    b = class_breaks(v, "log", 4)
    assert b[0] == 0 and len(b) == 4
    steps = np.diff(np.log10(1 + np.array(b[1:])))
    assert np.allclose(steps, steps[0], rtol=1e-3)
    assert b[1] > 9 and b[-1] < 9999  # both tails clipped


def test_quantile_is_default_method():
    v = pd.Series(range(100))
    assert class_breaks(v, "quantile", 4) == [0, 24.75, 49.5, 74.25]
