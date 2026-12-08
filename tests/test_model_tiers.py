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


def test_gpt_pair_uses_cheapest_luna_and_latest_sol():
    rows = [
        {"id": "gpt-4o-mini", "provider": "openai", "pricing": {"price_in": 0.15, "price_out": 0.6, "estimated": True}},
        {"id": "openai/gpt-6-luna-pro", "provider": "openrouter", "pricing": {"price_in": 2, "price_out": 8}},
        {"id": "openai/gpt-6-luna", "provider": "openrouter", "pricing": {"price_in": 0.1, "price_out": 0.5}},
        {"id": "gpt-6-luna", "provider": "openai", "pricing": {"price_in": 2, "price_out": 8, "estimated": True}},
        {"id": "openai/gpt-5.6-sol", "provider": "openrouter", "pricing": {"price_in": 5, "price_out": 30}},
        {"id": "openai/gpt-6.2-sol", "provider": "openrouter", "pricing": {"price_in": 2, "price_out": 10}},
        {"id": "openai/gpt-6.2-sol-pro", "provider": "openrouter", "pricing": {"price_in": 2, "price_out": 10}},
        {"id": "anthropic/claude-haiku-4.5", "provider": "openrouter", "pricing": {"price_in": 1, "price_out": 5}},
        {"id": "anthropic/claude-haiku-5.5", "provider": "openrouter", "pricing": {"price_in": 0.1, "price_out": 0.5}},
        {"id": "anthropic/claude-opus-4.1", "provider": "openrouter", "pricing": {"price_in": 15, "price_out": 75}},
        {"id": "anthropic/claude-opus-5.5", "provider": "openrouter", "pricing": {"price_in": 4, "price_out": 20}},
        {"id": "meta/muse-spark-1.3", "provider": "openrouter", "pricing": {"price_in": 1.25, "price_out": 4.25}},
        {"id": "meta/muse-wonder", "provider": "openrouter", "pricing": {"price_in": 4, "price_out": 20}},
        {"id": "x-ai/grok-4.20", "provider": "openrouter", "pricing": {"price_in": 1.25, "price_out": 2.5}},
        {"id": "x-ai/grok-4.7", "provider": "openrouter", "pricing": {"price_in": 2, "price_out": 6}},
        {"id": "z-ai/glm-5.3-flash", "provider": "openrouter", "pricing": {"price_in": 0.04, "price_out": 0.08}},
        {"id": "z-ai/glm-5.4", "provider": "openrouter", "pricing": {"price_in": 1.4, "price_out": 4.4}},
    ]
    view = panel_curated(rows, {"openai", "openrouter"}, {})
    titles = [item["provider"] for item in view["tiers"]]
    assert titles[0] == "GPT"
    assert titles == ["GPT", "Claude", "Muse", "Grok", "GLM"]
    gpt = view["tiers"][0]
    assert gpt["economy"] == "openai/gpt-6-luna"
    assert gpt["advanced"] == "openai/gpt-6.2-sol"
    assert gpt["economy_label"] == "GPT Luna 6"
    assert gpt["advanced_label"] == "GPT Sol 6.2"
    claude = view["tiers"][1]
    assert claude["economy_label"] == "Claude Haiku 5.5"
    assert claude["advanced_label"] == "Claude Opus 5.5"


def test_panel_curated_includes_price_label():
    chat = [
        {"id": "deepseek-flash", "label": "DeepSeek V4 Flash", "provider": "deepseek", "price_label": "$0.15/$0.6 per 1M · via DeepSeek"},
        {"id": "deepseek-v4-pro", "label": "DeepSeek V4 Pro", "provider": "deepseek", "price_label": "$0.66/$1.98 per 1M · via DeepSeek"},
    ]
    view = panel_curated(chat, {"deepseek"}, {"deepseek": ["deepseek-flash", "deepseek-v4-pro"]})
    assert view["curated"][0].get("price_label")