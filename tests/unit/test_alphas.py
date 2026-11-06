from wq_factory.db.alphas import create_alpha, get_alpha, mark_simulated
from wq_factory.platform.settings import canonical_settings, merge_settings


def test_canonical_settings_camel_case():
    settings = canonical_settings({"instrument_type": "EQUITY", "unit_handling": "VERIFY", "region": "USA"})
    assert settings["instrumentType"] == "EQUITY"
    assert settings["unitHandling"] == "VERIFY"
    assert settings["region"] == "USA"


def test_merge_settings_uses_defaults(config):
    settings = merge_settings(config, {"region": "EUR", "delay": 0})
    assert settings["region"] == "EUR"
    assert settings["delay"] == 0
    assert settings["universe"] == "TOP3000"


def test_create_alpha_dedupes(config):
    settings = {"region": "USA", "delay": 1}
    first = create_alpha(config, "rank(close)", settings)
    second = create_alpha(config, " rank(close) ", settings)
    assert first["id"] == second["id"]


def test_mark_simulated(config):
    settings = {"region": "USA", "delay": 1}
    alpha = create_alpha(config, "rank(close)", settings)
    mark_simulated(config, alpha["id"], "PLATFORM123", {"id": "PLATFORM123"})
    updated = get_alpha(config, alpha["id"])
    assert updated["platform_alpha_id"] == "PLATFORM123"
    assert updated["status"] == "SIMULATED"
