"""Small helper for structured Claude vision calls, shared by the image agent and the video scanner.

Same setup as app/server.py: key from ~/.openclaw/openclaw.json (env.vars.ANTHROPIC_API_KEY),
claude-opus-5-5, JSON-schema output, server-side refusal fallback.
"""
import base64, io, json, os

from PIL import Image

MODEL = "claude-opus-5-5"
HAIKU = "claude-haiku-5-5"   # no server-side fallback on Haiku
usage = {"input": 0, "output": 0, "calls": 0}  # running totals, for cost reports
usage_by_model = {}
OPENCLAW_CONFIG = os.path.expanduser("~/.openclaw/openclaw.json")


class ClaudeError(Exception):
    pass


def api_key():
    try:
        with open(OPENCLAW_CONFIG) as f:
            env = json.load(f)["env"]
        key = env.get("vars", {}).get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_API_KEY")
        if key:
            return key
    except Exception:
        pass
    return os.environ.get("ANTHROPIC_API_KEY", "")


_client = None


def client():
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic(api_key=api_key(), max_retries=3)
    return _client


def api_ready():
    """True if the API answers (False when out of credit or the key is bad), so callers can wait instead of failing badges."""
    try:
        client().messages.create(model="claude-haiku-5-5", max_tokens=1, messages=[{"role": "user", "content": "ok"}])
        return True
    except Exception as e:
        print(f"Claude API not ready: {str(e)[:160]}")
        return False


def image_block(img, max_px=1568, quality=85):
    """PIL image (or path) -> base64 image content block."""
    if not isinstance(img, Image.Image):
        img = Image.open(img)
    img = img.convert("RGB")
    if max(img.size) > max_px:
        img = img.copy()
        img.thumbnail((max_px, max_px), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.standard_b64encode(buf.getvalue()).decode()}}


def ask_json(content, schema, effort="medium", max_tokens=16000, model=MODEL):
    """One user turn (list of content blocks) -> dict matching `schema`. Raises ClaudeError."""
    import anthropic
    body = {"output_config": {"effort": effort, "format": {"type": "json_schema", "schema": schema}}}
    kw = {}
    if model != HAIKU:
        body["fallbacks"] = "default"
        kw["betas"] = ["server-side-fallback-2026-07-01"]
    try:
        with client().beta.messages.stream(
            model=model,
            max_tokens=max_tokens,
            extra_body=body,
            messages=[{"role": "user", "content": content}],
            **kw,
        ) as stream:
            resp = stream.get_final_message()
    except anthropic.APIStatusError as e:
        raise ClaudeError(f"API {e.status_code}: {e.message}")
    except anthropic.APIConnectionError as e:
        raise ClaudeError(f"connection error: {e}")
    usage["calls"] += 1
    usage["input"] += resp.usage.input_tokens
    usage["output"] += resp.usage.output_tokens
    u = usage_by_model.setdefault(model, {"input": 0, "output": 0})
    u["input"] += resp.usage.input_tokens
    u["output"] += resp.usage.output_tokens
    if resp.stop_reason == "refusal":
        raise ClaudeError("the model declined this request")
    if resp.stop_reason == "max_tokens":
        raise ClaudeError("answer was cut off (max_tokens)")
    text = next((b.text for b in resp.content if b.type == "text"), None)
    if text is None:
        raise ClaudeError(f"no answer ({resp.stop_reason})")
    return json.loads(text)
