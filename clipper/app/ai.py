"""Talk to whichever AI provider you have a key for.

Set any of these in .env (one is enough):
  ANTHROPIC_API_KEY   Claude          console.anthropic.com      (paid, best picks)
  OPENAI_API_KEY      OpenAI          platform.openai.com        (paid)
  GEMINI_API_KEY      Google Gemini   aistudio.google.com        (free tier)
  GROQ_API_KEY        Groq            console.groq.com           (free tier, best for shorter videos)

AI_ORDER sets which to try first (default: anthropic,openai,gemini,groq). If one fails or hits a
limit, the next one is tried. Each provider's model can be overridden with <NAME>_MODEL.
If a default model name has been retired, the server asks the provider for its current models
and picks a suitable one automatically.
"""
import os
import re

import httpx


KEYS_FILE = os.path.join(os.environ.get("DATA_DIR", "/data"), "keys.json")


def saved_keys() -> dict:
    """Keys entered on the Clip Studio Test AI keys page (these win over .env)."""
    import json
    try:
        with open(KEYS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_key(env: str, value: str) -> None:
    import json
    keys = saved_keys()
    keys[env] = clean(value)
    os.makedirs(os.path.dirname(KEYS_FILE), exist_ok=True)
    with open(KEYS_FILE, "w") as f:
        json.dump(keys, f)
    os.chmod(KEYS_FILE, 0o600)
    _discovered.clear()


def clean(raw: str) -> str:
    raw = re.sub(r"(\x1b)?\[20[01]~", "", raw or "")
    return re.sub(r"[^\x21-\x7e]", "", raw).strip("'\"")


def _key(env: str) -> str:
    """Read a key (page first, then .env), dropping invisible characters a paste can add."""
    saved = saved_keys()
    raw = saved[env] if env in saved else os.environ.get(env, "")
    return clean(raw)

# name: (base url, key env, model env, default model, words to look for when auto-picking a model)
OPENAI_STYLE = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "OPENAI_MODEL", "gpt-5-mini", ["gpt-5-mini", "mini"]),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY", "GROQ_MODEL", "openai/gpt-oss-120b",
             ["gpt-oss-120b", "llama-3.3-70b", "70b"]),
}
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
NAMES = {"anthropic": "Claude", "openai": "OpenAI", "gemini": "Gemini", "groq": "Groq"}
SKIP_WORDS = ("image", "tts", "audio", "embed", "live", "vision", "whisper", "guard", "transcribe", "realtime", "search")
_discovered: dict[str, str] = {}


def configured() -> list[str]:
    order = [p.strip() for p in os.environ.get("AI_ORDER", "anthropic,openai,gemini,groq").split(",") if p.strip()]
    keys = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY", **{k: v[1] for k, v in OPENAI_STYLE.items()}}
    return [p for p in order if p in keys and _key(keys[p])]


def ask(prompt: str) -> tuple[str, str]:
    """Send one prompt. Returns (reply text, provider name). Raises if every provider fails."""
    errors = []
    for p in configured():
        try:
            text = _call(p, prompt)
            if text.strip():
                return text, NAMES[p]
            errors.append(f"{NAMES[p]}: empty reply")
        except Exception as e:  # try the next provider
            errors.append(f"{NAMES[p]}: {str(e)[:200]}")
    raise RuntimeError("Every AI provider failed. " + " | ".join(errors))


def _call(p: str, prompt: str) -> str:
    if p == "anthropic":
        return _anthropic(prompt)
    if p == "gemini":
        return _gemini(prompt)
    return _openai_style(p, prompt)


def _gemini(prompt: str) -> str:
    """Native Gemini API with the x-goog-api-key header: works with new AQ. auth keys and old AIza keys.
    If a model is busy (503/429/500), wait and retry, then try other current Gemini models."""
    import time

    key = _key("GEMINI_API_KEY")
    forced = os.environ.get("GEMINI_MODEL")
    first = forced or _discovered.get("gemini") or "gemini-flash-latest"
    tried, last = [], None
    candidates = [first]
    while candidates:
        model = candidates.pop(0)
        if model in tried:
            continue
        tried.append(model)
        for wait in (0, 4, 10):
            time.sleep(wait)
            r = _gemini_post(key, model, prompt)
            if r.status_code not in (429, 500, 503):
                break
        last = r
        if r.status_code == 200:
            _discovered["gemini"] = model
            parts = r.json().get("candidates", [{}])[0].get("content", {}).get("parts", [])
            return "".join(x.get("text", "") for x in parts if not x.get("thought"))
        model_gone = r.status_code in (400, 404) and "model" in r.text.lower()
        busy = r.status_code in (429, 500, 503)
        if forced or not (model_gone or busy):
            break
        if len(tried) == 1:  # look up other models to fall back to
            candidates += [m for m in _gemini_models(key) if m not in tried][:3]
    raise RuntimeError(f"HTTP {last.status_code}: {last.text[:300]}")


def _gemini_post(key, model, prompt):
    return httpx.post(f"{GEMINI}/models/{model}:generateContent", timeout=300,
                      headers={"x-goog-api-key": key},
                      json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]})


def _gemini_models(key) -> list[str]:
    """Current Gemini text models, best first: flash, then flash-lite, then others."""
    try:
        r = httpx.get(f"{GEMINI}/models", timeout=60, headers={"x-goog-api-key": key}, params={"pageSize": 200})
        r.raise_for_status()
    except Exception:
        return []
    ids = sorted({m["name"].removeprefix("models/") for m in r.json().get("models", [])
                  if "generateContent" in m.get("supportedGenerationMethods", [])}, reverse=True)
    usable = [i for i in ids if not any(w in i.lower() for w in SKIP_WORDS)]
    stable = [i for i in usable if "preview" not in i and "exp" not in i] or usable
    flash = [i for i in stable if "flash" in i and "lite" not in i]
    lite = [i for i in stable if "flash" in i and "lite" in i]
    return flash + lite + [i for i in stable if i not in flash + lite]


def _anthropic(prompt: str) -> str:
    import anthropic

    model = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
    msg = anthropic.Anthropic(api_key=_key("ANTHROPIC_API_KEY")).messages.create(model=model, max_tokens=4000,
                                                messages=[{"role": "user", "content": prompt}])
    return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")


def _openai_style(name: str, prompt: str) -> str:
    base, key_env, model_env, default, prefer = OPENAI_STYLE[name]
    key = _key(key_env)
    model = os.environ.get(model_env) or _discovered.get(name) or default
    r = _chat(base, key, model, prompt)
    if r.status_code in (400, 404) and "model" in r.text.lower() and not os.environ.get(model_env):
        model = _discover(base, key, prefer)  # default model retired: pick a current one
        _discovered[name] = model
        r = _chat(base, key, model, prompt)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"] or ""


def _chat(base, key, model, prompt):
    return httpx.post(f"{base}/chat/completions", timeout=300,
                      headers={"Authorization": f"Bearer {key}"},
                      json={"model": model, "messages": [{"role": "user", "content": prompt}]})


def _discover(base, key, prefer) -> str:
    r = httpx.get(f"{base}/models", timeout=60, headers={"Authorization": f"Bearer {key}"})
    r.raise_for_status()
    ids = sorted({m["id"].removeprefix("models/") for m in r.json().get("data", [])}, reverse=True)
    usable = [i for i in ids if not any(w in i.lower() for w in SKIP_WORDS)]
    stable = [i for i in usable if "preview" not in i and "exp" not in i] or usable
    for word in prefer:
        for i in stable:
            if word in i:
                return i
    if stable:
        return stable[0]
    raise RuntimeError("Could not find a usable model for this key.")


def test_all() -> list[dict]:
    """Check every provider: not set, working (with the model used), or the error it gave."""
    keys = {"anthropic": "ANTHROPIC_API_KEY", "gemini": "GEMINI_API_KEY", **{k: v[1] for k, v in OPENAI_STYLE.items()}}
    out = []
    for p, env in keys.items():
        if not _key(env):
            out.append({"provider": NAMES[p], "status": "not set", "detail": ""})
            continue
        try:
            text = _call(p, "Reply with the word OK.")
            model = (os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5") if p == "anthropic" else
                     os.environ.get("GEMINI_MODEL") or _discovered.get(p) or "gemini-flash-latest" if p == "gemini" else
                     os.environ.get(OPENAI_STYLE[p][2]) or _discovered.get(p) or OPENAI_STYLE[p][3])
            out.append({"provider": NAMES[p], "status": "working", "detail": f"model {model}, replied: {text.strip()[:30]}"})
        except Exception as e:
            msg = str(e)
            if any(c in msg for c in ("HTTP 503", "HTTP 500", "high demand", "overloaded")):
                out.append({"provider": NAMES[p], "status": "busy",
                            "detail": "Key accepted, but the AI is busy right now. It will retry automatically. Tap Test again in a minute."})
                continue
            hint = ("The key looks wrong. Copy it again from the provider's site." if any(c in msg for c in ("401", "403", "invalid", "Invalid", "API key"))
                    else "Out of free quota or credit for now." if "429" in msg or "quota" in msg.lower() or "credit" in msg.lower()
                    else "")
            out.append({"provider": NAMES[p], "status": "error", "detail": f"{hint} {msg[:160]}".strip()})
    return out
