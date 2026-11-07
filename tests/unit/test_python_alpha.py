from wq_factory.db.alphas import create_alpha, get_alpha
from wq_factory.platform.settings import python_settings
from wq_factory.python_alphas.validate import validate_python_alpha

SIMPLE = '''from brain.alphas import alpha
import numpy as np
import numpy.typing as npt

@alpha(data=["close"], store=[])
def my_alpha(data, store) -> npt.NDArray[np.float32]:
    signal = -np.asarray(data.close[-1], dtype=np.float32)
    signal = np.nan_to_num(signal, nan=0.0).astype(np.float32)
    signal = signal - np.mean(signal)
    return signal.astype(np.float32)
'''


def test_python_settings_removes_unsupported_keys():
    settings = python_settings(
        {
            "language": "FASTEXPR",
            "lookback": 20,
            "region": "USA",
            "unitHandling": "VERIFY",
            "nanHandling": "ON",
            "testPeriod": "P1Y",
        }
    )
    assert settings["language"] == "PYTHON"
    assert settings["lookback"] == 20
    assert "unitHandling" not in settings
    assert "nanHandling" not in settings
    assert "testPeriod" not in settings


def test_validate_python_alpha_smoke():
    result = validate_python_alpha(SIMPLE, lookback=0)
    assert result["ok"] is True
    assert result["fields"] == ["close"]
    assert result["errors"] == []


def test_validate_python_alpha_rejects_nan():
    code = SIMPLE.replace(
        "signal = np.nan_to_num(signal, nan=0.0).astype(np.float32)",
        "signal = signal.astype(np.float32)",
    )
    result = validate_python_alpha(code, lookback=0)
    assert result["ok"] is False
    assert any("NaN" in error for error in result["errors"])


def test_create_python_alpha_preserves_indentation(config):
    settings = python_settings({"language": "PYTHON", "region": "USA", "lookback": 0})
    alpha = create_alpha(config, SIMPLE, settings)
    stored = get_alpha(config, alpha["id"])
    assert stored is not None
    assert "    signal = -np.asarray" in stored["expression"]
