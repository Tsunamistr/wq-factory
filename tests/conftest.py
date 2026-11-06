import pytest

from wq_factory.config import Config
from wq_factory.db.connection import init_db


@pytest.fixture()
def config(tmp_path):
    data = {
        "app": {
            "data_dir": "data",
            "reports_dir": "reports",
            "db_path": "data/test.sqlite3",
            "log_dir": "data/logs",
            "log_level": "DEBUG",
        },
        "platform": {"base_url": "https://api.worldquantbrain.com", "timeout_seconds": 5},
        "credentials": {"path": str(tmp_path / "credentials.json")},
        "simulation": {
            "defaults": {
                "instrument_type": "EQUITY",
                "region": "USA",
                "universe": "TOP3000",
                "delay": 1,
                "decay": 0,
                "neutralization": "NONE",
                "truncation": 0.0,
                "pasteurization": "ON",
                "unit_handling": "VERIFY",
                "nan_handling": "OFF",
                "language": "FASTEXPR",
                "visualization": False,
                "test_period": "P0Y0M",
                "max_trade": "OFF",
            },
            "poll_max_seconds": 60,
            "fallback_to_single": True,
        },
    }
    cfg = Config(root=tmp_path, data=data)
    init_db(cfg)
    return cfg
