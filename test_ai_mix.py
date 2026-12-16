import os

# 1. Load .env ឱ្យរួចរាល់មុន import ai_market_mix
env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
if os.path.exists(env_path):
    with open(env_path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    os.environ[k] = v

from ai_market_mix import analyze_market_mix

out = analyze_market_mix(
    model_id="consensus-6",
    image_b64="",
    image_mime="image/png",
    sym="XAUUSD",
    tf_label="M1",
    spot=3722.30,
    h1_label="Neutral",
    h1_adx=7,
    h1_rsi=62,
    recent_low=3700.0,
    recent_high=3740.0,
    fast_mode=False,
)

print("Consensus:", out.get("summary"), "| Latency(ms):", out.get("latency_ms"))
for m in out.get("models", []):
    print(f"- {m['model_label']}: {m['chart_bias']} | mode={m['mode']} | {m['vision_note']}")