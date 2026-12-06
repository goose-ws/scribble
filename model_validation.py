import os
import re
import logging
import requests

# Built-in size names that faster-whisper resolves to a download on its own.
# Pulled from faster-whisper when possible so the list stays correct if the
# library is upgraded; the fallback below covers the pinned version.
_FALLBACK_SHORTCUTS = {
    "tiny.en", "tiny", "base.en", "base", "small.en", "small", "medium.en",
    "medium", "large-v1", "large-v2", "large-v3", "large", "distil-large-v2",
    "distil-medium.en", "distil-small.en", "distil-large-v3", "large-v3-turbo",
    "turbo",
}

try:
    from faster_whisper.utils import _MODELS as _FW_MODELS
    BUILTIN_MODELS = set(_FW_MODELS.keys()) | _FALLBACK_SHORTCUTS
except Exception:
    BUILTIN_MODELS = _FALLBACK_SHORTCUTS

_REPO_ID_PATTERN = re.compile(r'^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$')


def validate_whisper_model(name, hf_token=None):
    """
    Check that a Whisper model name is something faster-whisper can load.

    Returns (status, message):
      'ok'         - model verified (or is a built-in size name)
      'invalid'    - definitely will not work; message explains why
      'unverified' - could not check (e.g. Hugging Face unreachable); the
                     caller should allow the value but warn
    """
    name = (name or '').strip()
    if not name:
        return 'invalid', 'Model name is empty.'

    if name in BUILTIN_MODELS:
        return 'ok', ''

    # A local directory containing a converted model is also valid.
    if os.path.isdir(name):
        if os.path.isfile(os.path.join(name, 'model.bin')):
            return 'ok', ''
        return 'invalid', f"Local folder '{name}' has no model.bin (not a CTranslate2 model)."

    if not _REPO_ID_PATTERN.match(name):
        return 'invalid', (
            f"'{name}' is not a built-in model size or a Hugging Face "
            f"'author/model' name."
        )

    headers = {}
    if hf_token:
        headers['Authorization'] = f'Bearer {hf_token}'

    try:
        resp = requests.get(
            f"https://huggingface.co/api/models/{name}",
            headers=headers, timeout=10
        )
    except requests.RequestException as e:
        logging.warning(f"Whisper model check could not reach Hugging Face: {e}")
        return 'unverified', 'Could not reach Hugging Face to check this model.'

    if resp.status_code == 404:
        return 'invalid', (
            f"'{name}' was not found on Hugging Face. If it is a private model, "
            f"set a Hugging Face token in Settings first."
        )
    if resp.status_code in (401, 403):
        return 'invalid', (
            f"Access to '{name}' was denied. It may be gated or private; check "
            f"your Hugging Face token and that you have accepted the model's terms."
        )
    if resp.status_code != 200:
        return 'unverified', f"Hugging Face returned HTTP {resp.status_code} while checking this model."

    try:
        files = [s.get('rfilename', '') for s in resp.json().get('siblings', [])]
    except Exception:
        return 'unverified', 'Hugging Face returned an unreadable response for this model.'

    if 'model.bin' not in files:
        return 'invalid', (
            f"'{name}' exists on Hugging Face but is not in CTranslate2 format "
            f"(no model.bin), so faster-whisper cannot load it. Look for models "
            f"with 'faster-whisper' or 'ct2' in the name."
        )

    return 'ok', ''
