from pathlib import Path

from engine import StateStore


def test_usage_pricing_settings_persist(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    store = StateStore(state_path)

    assert store.settings()["usage_currency"] == "USD"
    assert store.settings()["model_prices"]["gpt-6-luna"]["input"] == 0.1
    assert not any("qwen" in model or "tencent-hy" in model for model in store.settings()["model_prices"])

    store.update_settings(
        {
            "usage_currency": "USD",
            "model_prices": {
                "test-model": {
                    "input": 1.25,
                    "cached_input": 0.25,
                    "output": 5.0,
                }
            },
        }
    )

    reloaded = StateStore(state_path)
    settings = reloaded.settings()
    assert settings["usage_currency"] == "USD"
    assert settings["model_prices"]["test-model"]["output"] == 5.0
