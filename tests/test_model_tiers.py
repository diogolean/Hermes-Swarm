from hermes_swarm.model_tiers import _resolve_tier_pair, panel_curated


def test_openai_tier_falls_back_to_vision_advanced():
    rows = [
        {
            "id": "gpt-4o-mini",
            "provider": "openai",
            "vision": True,
            "pricing": {"price_in": 0.15, "price_out": 0.6},
            "price_label": "$0.15/$0.6 per 1M · via OpenAI",
        },
        {
            "id": "gpt-4o",
            "provider": "openai",
            "vision": True,
            "pricing": {"price_in": 2.5, "price_out": 10},
            "price_label": "$2.5/$10 per 1M · via OpenAI",
        },
    ]
    econ, adv = _resolve_tier_pair("openai", rows, [])
    assert econ == "gpt-4o-mini"
    assert adv == "gpt-4o"


def test_gpt_pair_uses_cheapest_luna_and_strongest_sol():
    rows = [
        {"id": "gpt-4o-mini", "provider": "openai", "pricing": {"price_in": 0.15, "price_out": 0.6}},
        {"id": "openai/gpt-6-luna-pro", "provider": "openrouter", "pricing": {"price_in": 2, "price_out": 8}},
        {"id": "openai/gpt-6-luna", "provider": "openrouter", "pricing": {"price_in": 0.4, "price_out": 1.2}},
        {"id": "gpt-6-luna", "provider": "openai", "pricing": {"price_in": 0.9, "price_out": 2}},
        {"id": "openai/gpt-5.6-sol", "provider": "openrouter", "pricing": {"price_in": 1.2, "price_out": 4}},
        {"id": "openai/gpt-5.6-sol-pro", "provider": "openrouter", "pricing": {"price_in": 3, "price_out": 12}},
    ]
    view = panel_curated(rows, {"openai", "openrouter"}, {})
    gpt = next(item for item in view["tiers"] if item["provider"] == "GPT")
    assert gpt["economy"] == "openai/gpt-6-luna"
    assert gpt["economy_provider"] == "openrouter"
    assert gpt["advanced"] == "openai/gpt-5.6-sol-pro"
    assert gpt["economy_label"] == "GPT Luna"
    assert gpt["advanced_label"] == "GPT Sol"
    assert "0.4" in gpt["economy_price"]
    assert "OR" in gpt["economy_price"]


def test_panel_curated_includes_price_label():
    chat = [
        {"id": "deepseek-flash", "label": "DeepSeek V4 Flash", "provider": "deepseek", "price_label": "$0.15/$0.6 per 1M · via DeepSeek"},
        {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro", "provider": "deepseek", "price_label": "$0.66/$1.98 per 1M · via DeepSeek"},
    ]
    view = panel_curated(chat, {"deepseek"}, {"deepseek": ["deepseek-flash", "deepseek-v4-pro"]})
    assert view["curated"][0].get("price_label")