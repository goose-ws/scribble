import os
import json
import time
import base64
import requests
import logging
import pytz
import re
from datetime import datetime
from database import db
from models import LLMLog, DiscordLog, Session
from string import Template

# --- ERRORS ---

class SummaryGenerationError(Exception):
    """
    Raised for expected, already-diagnosed failures (e.g. we've exhausted our
    retries on a transient provider outage). The message is written to be
    read as-is by a human, so callers should surface str(e) directly instead
    of a full traceback.
    """
    pass


# --- HELPER FUNCTIONS ---

def calculate_cost(prompt_tokens, completion_tokens, config):
    try:
        input_cost_str = str(config.get('llm_input_cost', '0')).strip()
        output_cost_str = str(config.get('llm_output_cost', '0')).strip()
        
        def safe_float(val):
            try: return float(val)
            except ValueError: return 0.0

        input_cost_per_m = safe_float(input_cost_str)
        output_cost_per_m = safe_float(output_cost_str)
        
        cost = (prompt_tokens * input_cost_per_m / 1_000_000) + \
               (completion_tokens * output_cost_per_m / 1_000_000)
        return round(cost, 6)
    except Exception as e:
        logging.error(f"Cost Calculation Error: {e}")
        return 0.0

def clean_markdown(text):
    DIVIDER = "~~          ~~"

    text = re.sub(r'^#{4,}\s*', '### ', text, flags=re.MULTILINE)
    text = re.sub(r'^\s*\*\*\*\s*$', DIVIDER, text, flags=re.MULTILINE)
    text = re.sub(r'\s*' + re.escape(DIVIDER) + r'\s*', f'\n\n{DIVIDER}\n\n', text)
    
    return text.strip()

def format_duration(seconds):
    return f"{seconds:.3f}s"

def format_hms(seconds):
    """Compact duration for recaps, e.g. 40m 54s or 3h 12m 05s."""
    seconds = int(round(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def build_transcription_line(session, transcript_path=None):
    """
    One recap line describing the transcription: Whisper model, audio length,
    word count and transcription time. Parts that were never recorded (e.g.
    sessions transcribed before this was tracked) are simply left out.
    """
    parts = []
    if session.whisper_model_used:
        parts.append(f"Whisper: `{session.whisper_model_used}`")
    if session.audio_duration_seconds:
        parts.append(f"Audio: `{format_hms(session.audio_duration_seconds)}`")

    text = session.transcript_text or ''
    if not text and transcript_path and os.path.exists(transcript_path):
        try:
            with open(transcript_path, 'r', encoding='utf-8') as f:
                text = f.read()
        except Exception:
            text = ''
    words = len(text.split())
    if words:
        parts.append(f"Words: `{words:,}`")

    if session.transcription_seconds:
        parts.append(f"Transcribed in: `{format_hms(session.transcription_seconds)}`")

    return ("🎙️ " + " | ".join(parts) + "\n") if parts else ""


def format_wait(seconds):
    """Human-readable form of a retry delay, e.g. 45 -> '45s', 300 -> '5m', 3600 -> '1h'."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m{secs}s" if secs else f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins}m" if mins else f"{hours}h"

def log_llm_request(provider, model, usage, timing, req_data, res_data, status, finish_reason, config):
    req_str = json.dumps(req_data)
    res_str = json.dumps(res_data)
    
    if config.get('db_space_saver'):
        if 'contents' in req_data:
            try:
                for c in req_data['contents']:
                    for p in c.get('parts', []):
                        if 'inlineData' in p: p['inlineData']['data'] = "[TRUNCATED]"
                req_str = json.dumps(req_data)
            except: pass

        try:
            items = res_data if isinstance(res_data, list) else [res_data]
            
            data_modified = False
            for item in items:
                if 'candidates' in item:
                    for cand in item['candidates']:
                        if 'content' in cand and 'parts' in cand['content']:
                            for part in cand['content']['parts']:
                                if 'thought' in part:
                                    part['thought'] = "[TRUNCATED]"
                                    data_modified = True
            
            if data_modified:
                res_str = json.dumps(res_data)
        except Exception:
            pass

    log_entry = LLMLog(
        provider=provider,
        model_name=model,
        prompt_tokens=usage.get('prompt', 0),
        completion_tokens=usage.get('completion', 0),
        total_tokens=usage.get('total', 0),
        cost=usage.get('cost', 0.0),
        duration_seconds=timing,
        http_status=status,
        finish_reason=finish_reason,
        request_json=req_str,
        response_json=res_str
    )
    db.session.add(log_entry)
    db.session.commit()

# --- RECAP CONTEXT BUILDER ---

def build_recap_context_file(session, config):
    import tempfile

    campaign = session.campaign
    if not campaign.recap_context_enabled:
        return None

    count = int(campaign.recap_context_count or 0)

    query = (
        Session.query
        .filter(
            Session.campaign_id == session.campaign_id,
            Session.id != session.id,
            Session.summary_text != None,
            Session.summary_text != ''
        )
        .order_by(Session.session_number.desc())
    )

    if count > 0:
        query = query.limit(count)

    prior_sessions = query.all()

    if not prior_sessions:
        return None

    prior_sessions = list(reversed(prior_sessions))

    target_tz_str = os.environ.get('TZ', 'UTC')
    try:
        local_tz = pytz.timezone(target_tz_str)
    except Exception:
        local_tz = None

    lines = ["=== Previous Session Recaps ==="]
    for s in prior_sessions:
        try:
            if local_tz:
                utc_dt = s.session_date.replace(tzinfo=pytz.utc)
                date_str = utc_dt.astimezone(local_tz).strftime('%B %-d, %Y')
            else:
                date_str = s.session_date.strftime('%B %d, %Y')
        except Exception:
            date_str = s.session_date.strftime('%B %d, %Y')
        lines.append(f"\n--- Session {s.session_number} ({date_str}) ---\n")
        lines.append(s.summary_text.strip())

    context_text = "\n".join(lines)

    tmp = tempfile.NamedTemporaryFile(
        mode='w', suffix='.txt', prefix='recap_context_',
        delete=False, encoding='utf-8'
    )
    tmp.write(context_text)
    tmp.close()

    return tmp.name


# --- AUTO MODEL SELECTION ---
#
# When "Auto determine latest model" is on, the model name is looked up from
# the provider's own model list instead of using the typed-in value. Results
# are cached for a few hours so we are not listing models on every summary.
# If a lookup fails, the last good result is used, and failing that, a
# fallback (see each function).
#
# "Latest" depends on the provider, because newest is not always what you want
# (a newer, bigger tier can cost much more). Change these constants to
# follow a different tier:
#   Google    - Gemini elemental names (gemini-4-hydrogen, ...): the element is
#               a tier, not a version. Hydrogen is the fast, free-tier model.
#   OpenAI    - the newest plain flagship "gpt-N" / "gpt-N.M" model (variants
#               such as -mini, -nano, -pro and dated snapshots are skipped).
#   Anthropic - the most recently released model of AUTO_ANTHROPIC_TIER.
# Ollama is not supported: it only lists whatever is installed locally.
AUTO_CACHE_SECONDS = 6 * 60 * 60

AUTO_GEMINI_TIER = "hydrogen"
AUTO_GEMINI_FALLBACK = "gemini-4-hydrogen"

AUTO_OPENAI_PATTERN = re.compile(r'^gpt-(\d+(?:\.\d+)?)$')

AUTO_ANTHROPIC_TIER = "sonnet"

AUTO_MODEL_PROVIDERS = ('Google', 'OpenAI', 'Anthropic')

_auto_model_cache = {}  # provider -> {'model': str, 'fetched_at': float}


def _auto_cache_get(provider):
    """Returns (cached_model_or_None, is_fresh)."""
    entry = _auto_model_cache.get(provider)
    if not entry:
        return None, False
    return entry['model'], (time.time() - entry['fetched_at']) < AUTO_CACHE_SECONDS


def _auto_cache_set(provider, model):
    _auto_model_cache[provider] = {'model': model, 'fetched_at': time.time()}


def resolve_latest_gemini_model(config, fallback_model=None):
    """
    Newest generateContent-capable Gemini model in AUTO_GEMINI_TIER.

    On failure falls back to the last good result, then the typed model (only
    if it looks like a Gemini model, since the typed model may belong to a
    different provider), then AUTO_GEMINI_FALLBACK.
    """
    cached, fresh = _auto_cache_get('Google')
    if cached and fresh:
        return cached
    typed_ok = fallback_model if (fallback_model or '').startswith('gemini') else None
    fallback = cached or typed_ok or AUTO_GEMINI_FALLBACK

    api_key = config.get('google_api_key')
    if not api_key:
        return fallback

    pattern = re.compile(r'^models/gemini-(\d+(?:\.\d+)?)-' + re.escape(AUTO_GEMINI_TIER) + r'$')
    best_version = None
    best_name = None

    try:
        page_token = None
        while True:
            params = {'key': api_key, 'pageSize': 1000}
            if page_token:
                params['pageToken'] = page_token
            resp = requests.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params=params, timeout=15
            )
            if resp.status_code != 200:
                raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()

            for m in data.get('models', []):
                if 'generateContent' not in m.get('supportedGenerationMethods', []):
                    continue
                match = pattern.match(m.get('name', ''))
                if not match:
                    continue
                version = float(match.group(1))
                if best_version is None or version > best_version:
                    best_version = version
                    best_name = m['name'].split('/', 1)[1]

            page_token = data.get('nextPageToken')
            if not page_token:
                break
    except Exception as e:
        logging.warning(f"Auto model lookup (Google) failed ({e}); using {fallback}")
        return fallback

    if not best_name:
        logging.warning(f"Auto model lookup (Google) found no '{AUTO_GEMINI_TIER}' model; using {fallback}")
        return fallback

    _auto_cache_set('Google', best_name)
    logging.info(f"Auto model selection (Google) resolved to {best_name}")
    return best_name


def resolve_latest_openai_model(config, fallback_model):
    """Newest plain flagship gpt-N model. Falls back to the typed model."""
    cached, fresh = _auto_cache_get('OpenAI')
    if cached and fresh:
        return cached
    fallback = cached or fallback_model

    api_key = config.get('openai_api_key')
    if not api_key:
        return fallback

    try:
        resp = requests.get(
            "https://api.openai.com/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15
        )
        if resp.status_code != 200:
            raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
        ids = [m.get('id', '') for m in resp.json().get('data', [])]
    except Exception as e:
        logging.warning(f"Auto model lookup (OpenAI) failed ({e}); using {fallback}")
        return fallback

    best_version = None
    best_name = None
    for model_id in ids:
        match = AUTO_OPENAI_PATTERN.match(model_id)
        if not match:
            continue
        version = float(match.group(1))
        if best_version is None or version > best_version:
            best_version = version
            best_name = model_id

    if not best_name:
        logging.warning(f"Auto model lookup (OpenAI) found no plain 'gpt-N' model; using {fallback}")
        return fallback

    _auto_cache_set('OpenAI', best_name)
    logging.info(f"Auto model selection (OpenAI) resolved to {best_name}")
    return best_name


def resolve_latest_anthropic_model(config, fallback_model):
    """Most recently released model whose ID contains AUTO_ANTHROPIC_TIER."""
    cached, fresh = _auto_cache_get('Anthropic')
    if cached and fresh:
        return cached
    fallback = cached or fallback_model

    api_key = config.get('anthropic_api_key')
    if not api_key:
        return fallback

    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    best_created = None
    best_name = None

    try:
        after_id = None
        while True:
            params = {'limit': 1000}
            if after_id:
                params['after_id'] = after_id
            resp = requests.get(
                "https://api.anthropic.com/v1/models",
                headers=headers, params=params, timeout=15
            )
            if resp.status_code != 200:
                raise Exception(f"HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()

            for m in data.get('data', []):
                model_id = m.get('id', '')
                if AUTO_ANTHROPIC_TIER not in model_id:
                    continue
                created = m.get('created_at', '')  # ISO timestamps sort correctly as text
                if best_created is None or created > best_created:
                    best_created = created
                    best_name = model_id

            if data.get('has_more') and data.get('last_id'):
                after_id = data['last_id']
            else:
                break
    except Exception as e:
        logging.warning(f"Auto model lookup (Anthropic) failed ({e}); using {fallback}")
        return fallback

    if not best_name:
        logging.warning(f"Auto model lookup (Anthropic) found no '{AUTO_ANTHROPIC_TIER}' model; using {fallback}")
        return fallback

    _auto_cache_set('Anthropic', best_name)
    logging.info(f"Auto model selection (Anthropic) resolved to {best_name}")
    return best_name


def resolve_auto_model(provider, config, typed_model):
    """Pick the model for `provider` in auto mode. typed_model is the fallback."""
    if provider == 'Google':
        return resolve_latest_gemini_model(config, typed_model)
    if provider == 'OpenAI':
        return resolve_latest_openai_model(config, typed_model)
    if provider == 'Anthropic':
        return resolve_latest_anthropic_model(config, typed_model)
    return typed_model


# --- PROVIDER FUNCTIONS ---

def send_google(prompt, transcript_path, config, recap_context_path=None):
    api_key = config.get('google_api_key')
    if not api_key:
        raise Exception("Google API Key is missing. Please configure it in Settings.")
        
    model = config['active_llm_model']
    
    with open(transcript_path, "rb") as f:
        encoded_file = base64.b64encode(f.read()).decode('utf-8')

    parts = [{"inlineData": {"mimeType": "text/plain", "data": encoded_file}}]

    if recap_context_path:
        with open(recap_context_path, "rb") as f:
            encoded_recap = base64.b64encode(f.read()).decode('utf-8')
        parts.append({"inlineData": {"mimeType": "text/plain", "data": encoded_recap}})

    parts.append({"text": prompt})

    payload = {
        "contents": [{"parts": parts}]
    }

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?key={api_key}"
    
    start_time = time.time()
    response = requests.post(url, json=payload)
    duration = time.time() - start_time
    
    try:
        res_json = response.json()
    except:
        res_json = {"error": response.text}

    # Gemini's streamGenerateContent endpoint can fail *mid-stream*: it still
    # responds with HTTP 200, but the JSON array's final element is an
    # {"error": {...}} object instead of another candidate chunk. If we only
    # look at res_json[-1] for usage/finishReason, that error chunk gets
    # treated as "no usage data" while the partial text from earlier chunks
    # still looks like a (truncated) success — so the failure goes unnoticed
    # and unretried. Scan every chunk, remember the last *valid* one for
    # usage/finish data, and treat any embedded error as a real failure.
    error_info = None
    last_valid_chunk = None
    full_text = ""
    returned_model = model

    try:
        items = res_json if isinstance(res_json, list) else [res_json]
        for chunk in items:
            if not isinstance(chunk, dict):
                continue
            if 'error' in chunk:
                error_info = chunk['error']
                continue
            if 'modelVersion' in chunk:
                returned_model = chunk['modelVersion']
            if 'candidates' in chunk:
                last_valid_chunk = chunk
                for part in chunk['candidates'][0]['content']['parts']:
                    full_text += part.get('text', '')
    except Exception as e:
        logging.error(f"Error parsing Gemini response: {e}")

    meta = (last_valid_chunk or {}).get('usageMetadata', {})
    usage = {
        'prompt': meta.get('promptTokenCount', 0),
        'completion': meta.get('candidatesTokenCount', 0) + meta.get('thoughtsTokenCount', 0),
        'total': meta.get('totalTokenCount', 0)
    }
    usage['cost'] = calculate_cost(usage['prompt'], usage['completion'], config)

    if error_info:
        finish_reason = f"STREAM_ERROR:{error_info.get('status', 'ERROR')}"
    elif last_valid_chunk:
        finish_reason = last_valid_chunk.get('candidates', [{}])[0].get('finishReason', 'UNKNOWN')
    else:
        finish_reason = "PARSE_ERROR"

    log_llm_request('Google', returned_model, usage, duration, payload, res_json, response.status_code, finish_reason, config)

    if error_info:
        err_code = error_info.get('code', response.status_code)
        err_status = error_info.get('status', 'UNAVAILABLE')
        err_message = error_info.get('message', 'Unknown streaming error')
        raise Exception(f"Gemini API Error ({err_code} {err_status}): {err_message}")

    if response.status_code != 200 or not full_text:
        raise Exception(f"Gemini API Error: {response.text}")

    stats = {
        'provider': 'Google',
        'model': returned_model,
        'duration': duration,
        'tokens': usage
    }
    return full_text, stats

def send_anthropic(prompt, transcript_path, config, recap_context_path=None):
    api_key = config.get('anthropic_api_key')
    if not api_key:
        raise Exception("Anthropic API Key is missing. Please configure it in Settings.")
        
    model = config['active_llm_model']
    
    files_url = "https://api.anthropic.com/v1/files"
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "files-api-2025-04-14"
    }
    
    with open(transcript_path, 'rb') as f:
        file_response = requests.post(files_url, headers=headers,
                                      files={"file": (os.path.basename(transcript_path), f, "text/plain")})
    
    if file_response.status_code not in [200, 201]:
         raise Exception(f"Anthropic File Upload Failed: {file_response.text}")
         
    file_id = file_response.json().get('id')

    recap_file_id = None
    if recap_context_path:
        with open(recap_context_path, 'rb') as f:
            recap_response = requests.post(files_url, headers=headers,
                                           files={"file": ("previous_recaps.txt", f, "text/plain")})
        if recap_response.status_code in [200, 201]:
            recap_file_id = recap_response.json().get('id')
        else:
            logging.warning(f"Anthropic recap context upload failed: {recap_response.text}")

    content = [
        {"type": "text", "text": prompt},
        {"type": "document", "source": {"type": "file", "file_id": file_id}}
    ]
    if recap_file_id:
        content.append({"type": "document", "source": {"type": "file", "file_id": recap_file_id}})

    msg_url = "https://api.anthropic.com/v1/messages"
    payload = {
        "model": model,
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": content}]
    }
    
    try:
        start_time = time.time()
        response = requests.post(msg_url, headers=headers, json=payload)
        duration = time.time() - start_time

        res_json = response.json()

        usage = {
            'prompt': res_json.get('usage', {}).get('input_tokens', 0),
            'completion': res_json.get('usage', {}).get('output_tokens', 0),
        }
        usage['total'] = usage['prompt'] + usage['completion']
        usage['cost'] = calculate_cost(usage['prompt'], usage['completion'], config)

        content_list = res_json.get('content', [])
        full_text = "".join([c['text'] for c in content_list if c['type'] == 'text'])
        finish_reason = res_json.get('stop_reason', 'unknown')
        returned_model = res_json.get('model', model)

        log_llm_request('Anthropic', returned_model, usage, duration, payload, res_json, response.status_code, finish_reason, config)

        if response.status_code != 200:
            raise Exception(f"Anthropic API Error: {response.text}")

        stats = {
            'provider': 'Anthropic',
            'model': returned_model,
            'duration': duration,
            'tokens': usage
        }
        return full_text, stats

    finally:
        # Clean up uploaded files from Anthropic's servers
        for file_id in filter(None, [file_id, recap_file_id]):
            try:
                requests.delete(f"{files_url}/{file_id}", headers=headers, timeout=10)
            except Exception:
                pass

def send_openai(prompt, transcript_path, config, recap_context_path=None):
    api_key = config.get('openai_api_key')
    if not api_key:
        raise Exception("OpenAI API Key is missing. Please configure it in Settings.")

    model = config['active_llm_model']

    with open(transcript_path, "rb") as f:
        encoded_file = base64.b64encode(f.read()).decode('utf-8')

    content = [
        {
            "type": "input_file",
            "filename": os.path.basename(transcript_path),
            "file_data": f"data:text/plain;base64,{encoded_file}"
        }
    ]

    if recap_context_path:
        with open(recap_context_path, "rb") as f:
            encoded_recap = base64.b64encode(f.read()).decode('utf-8')
        content.append({
            "type": "input_file",
            "filename": "previous_recaps.txt",
            "file_data": f"data:text/plain;base64,{encoded_recap}"
        })

    content.append({"type": "input_text", "text": prompt})

    payload = {
        "model": model,
        "input": [{"role": "user", "content": content}]
    }

    url = "https://api.openai.com/v1/responses"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    start_time = time.time()
    response = requests.post(url, headers=headers, json=payload)
    duration = time.time() - start_time

    res_json = response.json()

    # Responses API uses input_tokens/output_tokens, not prompt_tokens/completion_tokens
    usage_data = res_json.get('usage', {})
    usage = {
        'prompt': usage_data.get('input_tokens', 0),
        'completion': usage_data.get('output_tokens', 0),
        'total': usage_data.get('total_tokens', 0)
    }
    usage['cost'] = calculate_cost(usage['prompt'], usage['completion'], config)

    # Responses API returns output_text as a convenience field;
    # fall back to walking the output array if it's absent
    full_text = res_json.get('output_text', '')
    if not full_text:
        for item in res_json.get('output', []):
            for part in item.get('content', []):
                if part.get('type') == 'output_text':
                    full_text += part.get('text', '')

    # Responses API uses top-level 'status', not choices[].finish_reason
    finish_reason = res_json.get('status', 'unknown')
    returned_model = res_json.get('model', model)

    log_llm_request('OpenAI', returned_model, usage, duration, payload, res_json, response.status_code, finish_reason, config)

    if response.status_code != 200:
        raise Exception(f"OpenAI API Error: {response.text}")

    stats = {
        'provider': 'OpenAI',
        'model': returned_model,
        'duration': duration,
        'tokens': usage
    }
    return full_text, stats

def send_ollama(prompt, transcript_path, config, recap_context_path=None):
    base_url = config.get('ollama_url') or os.environ.get("OLLAMA_URL", "http://ollama:11434")
    model = config['active_llm_model']
    
    if not base_url.startswith('http'):
        base_url = f"http://{base_url}"
    base_url = base_url.rstrip('/')
    
    url = f"{base_url}/v1/chat/completions"
    
    with open(transcript_path, "r", encoding="utf-8", errors="ignore") as f:
        file_content = f.read()

    recap_section = ""
    if recap_context_path:
        with open(recap_context_path, "r", encoding="utf-8", errors="ignore") as f:
            recap_content = f.read()
        recap_section = f"\n\n### previous_recaps.txt\n{recap_content}"

    combined_content = f"{prompt}\n\n### {os.path.basename(transcript_path)}\n{file_content}{recap_section}"
    
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": combined_content}],
        "stream": False
    }

    start_time = time.time()
    response = requests.post(url, json=payload)
    duration = time.time() - start_time
    
    res_json = response.json()
    
    usage_data = res_json.get('usage', {})
    usage = {
        'prompt': usage_data.get('prompt_tokens', 0),
        'completion': usage_data.get('completion_tokens', 0),
        'total': usage_data.get('total_tokens', 0)
    }
    
    full_text = res_json.get('choices', [{}])[0].get('message', {}).get('content', '')
    finish_reason = res_json.get('choices', [{}])[0].get('finish_reason', 'unknown')
    returned_model = res_json.get('model', model)

    log_llm_request('Ollama', returned_model, usage, duration, payload, res_json, response.status_code, finish_reason, config)
    
    stats = {
        'provider': 'Ollama',
        'model': returned_model,
        'duration': duration,
        'tokens': usage
    }
    return full_text, stats

# --- DISCORD LOGIC ---
def send_discord_request(url, payload, session_id=None):
    start_time = time.time()
    try:
        response = requests.post(url, json=payload)
        duration = time.time() - start_time
        
        try:
            res_json = response.json()
        except:
            res_json = {"body": response.text}
            
        log = DiscordLog(
            session_id=session_id,
            message_id=str(res_json.get('id', '')),
            channel_id=str(res_json.get('channel_id', '')),
            content=payload.get('content', '')[:3000],
            duration_seconds=duration,
            http_status=response.status_code,
            request_json=json.dumps(payload),
            response_json=json.dumps(res_json)
        )
        db.session.add(log)
        db.session.commit()
        
        return response
    except Exception as e:
        logging.error(f"Discord Request Failed: {e}")
        class DummyResponse:
            status_code = 500
            text = str(e)
            def json(self): return {}
        return DummyResponse()

def split_into_discord_chunks(text, limit=1900):
    """
    Split `text` into Discord-safe message chunks without ever cutting a word
    in half.

    Two bugs fed into #62:
      1. Oversized paragraphs were hard-sliced with `p[i:i+1900]`, a blind
         character-count cut with no regard for word boundaries.
      2. Paragraphs were only ever detected via a literal '\\n\\n'. A manually
         edited recap pasted back in (different line endings, or blank lines
         collapsed to single newlines) could silently fail to split into
         paragraphs at all, producing one giant blob that then hit bug #1.

    This normalizes line endings, treats any run of blank lines as a
    paragraph break (not just an exact '\\n\\n'), and — for any paragraph
    still over the limit — packs it word-by-word so a break only ever lands
    on whitespace. The only remaining case where a token can still get cut is
    a single "word" longer than the whole limit (e.g. a giant URL with no
    spaces), which has no valid boundary to break on regardless.
    """
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    paragraphs = [p.strip() for p in re.split(r'\n\s*\n', text) if p.strip()]

    chunks = []
    for p in paragraphs:
        if len(p) <= limit:
            chunks.append(p)
            continue

        current = ""
        for word in p.split(' '):
            if len(word) > limit:
                # A single unbreakable token longer than the limit — the only
                # case with no valid word boundary, so fall back to a hard cut.
                if current:
                    chunks.append(current)
                    current = ""
                for i in range(0, len(word), limit):
                    chunks.append(word[i:i + limit])
                continue

            candidate = f"{current} {word}".strip() if current else word
            if len(candidate) > limit:
                chunks.append(current)
                current = word
            else:
                current = candidate

        if current:
            chunks.append(current)

    return chunks

def send_discord(summary_text, webhook_url, title_date, session_id=None):
    if not webhook_url:
        return
        
    title = f"{title_date} Session Recap"
    
    start_payload = {
        "content": f"# {title}",
        "thread_name": title
    }
    
    res = send_discord_request(f"{webhook_url}?wait=true", start_payload, session_id)
    
    if res.status_code not in [200, 201, 204]:
        logging.error(f"Discord Thread Creation Failed: {res.text}")
        thread_webhook = webhook_url
    else:
        try:
            thread_id = res.json().get('id')
            thread_webhook = f"{webhook_url}?thread_id={thread_id}"
        except:
            thread_webhook = webhook_url

    for chunk in split_into_discord_chunks(summary_text, limit=1900):
        send_discord_request(thread_webhook, {"content": chunk}, session_id)
        time.sleep(0.75)

# --- MAIN ENGINE ENTRY ---
def run_summary(job, config, post_to_discord_enabled=True):
    session = Session.query.get(job.session_id)

    transcript_path = os.path.join(session.directory_path, "session_transcript.txt")

    if not os.path.exists(transcript_path):
        if session.transcript_text:
            os.makedirs(session.directory_path, exist_ok=True)
            with open(transcript_path, 'w', encoding='utf-8') as f:
                f.write(session.transcript_text)
            job.logs += "\n[System] Restored transcript file from database."
        else:
            raise Exception("Transcript file not found (Disk or DB).")

    from app import apply_transcript_options
    with open(transcript_path, 'r', encoding='utf-8', errors='replace') as f:
        raw_transcript = f.read()

    processed_transcript = apply_transcript_options(raw_transcript, session.campaign, session=session)

    effective_transcript_path = None  # initialized here so finally can always reference it
    recap_context_path = None

    try:
        if processed_transcript != raw_transcript:
            import tempfile
            tmp = tempfile.NamedTemporaryFile(
                mode='w', suffix='.txt', encoding='utf-8', delete=False
            )
            tmp.write(processed_transcript)
            tmp.close()
            effective_transcript_path = tmp.name
            job.logs += "\n[System] Transcript processing applied (rename/timestamps/consolidation)."
        else:
            effective_transcript_path = transcript_path

        prompt = session.effective_prompt()
        if not prompt:
            prompt = "Summarize this DnD session."

        template = Template(prompt)

        target_tz_str = os.environ.get('TZ', 'UTC')
        try:
            local_tz = pytz.timezone(target_tz_str)
            utc_dt = session.session_date.replace(tzinfo=pytz.utc)
            local_dt = utc_dt.astimezone(local_tz)
            formatted_date = local_dt.strftime("%B %-d, %Y")
        except Exception:
            formatted_date = session.session_date.strftime("%B %d, %Y")

        prompt = template.safe_substitute(
            campaignName=session.campaign.name,
            sessionNumber=session.session_number,
            sessionDate=formatted_date
        )

        # Precedence: session override > campaign override > global config default.
        effective_provider = session.effective_llm_provider(config)
        effective_model = session.effective_llm_model(config)

        # Auto mode only replaces the *global default* model. A campaign or
        # session that sets its own model still wins. Ollama is not supported.
        has_model_override = bool(
            session.session_llm_model or (session.campaign and session.campaign.llm_model)
        )
        if (effective_provider in AUTO_MODEL_PROVIDERS
                and config.get('llm_model_auto')
                and not has_model_override):
            typed_model = effective_model
            effective_model = resolve_auto_model(effective_provider, config, typed_model)
            looked_up, _ = _auto_cache_get(effective_provider)
            if looked_up == effective_model:
                job.logs += f"\nAuto-selected {effective_provider} model: {effective_model}"
            else:
                job.logs += (f"\nCould not determine the latest {effective_provider} model; "
                             f"using fallback model: {effective_model}")

        config['active_llm_provider'] = effective_provider
        config['active_llm_model'] = effective_model

        provider = effective_provider
        job.logs += f"\nStarting Summary with {provider} ({effective_model})..."

        try:
            recap_context_path = build_recap_context_file(session, config)
            if recap_context_path:
                job.logs += "\nRecap context file built — attaching previous recaps."
        except Exception as e:
            logging.warning(f"Failed to build recap context: {e}")
            job.logs += f"\nWarning: Could not build recap context ({e}). Continuing without it."

        RETRYABLE = ('503', '429', 'UNAVAILABLE', 'RESOURCE_EXHAUSTED', 'Too Many Requests', 'overloaded')
        # Backoff schedule for transient provider errors (overload/rate-limit).
        # One entry per retry — the Nth retry waits RETRY_DELAYS[N-1] before
        # trying again. Caps out at 1 hour between attempts.
        RETRY_DELAYS = [30, 60, 120, 300, 600, 1200, 1800, 3600]
        MAX_ATTEMPTS = len(RETRY_DELAYS) + 1  # initial attempt + one per delay

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                if provider == 'Google':
                    summary, stats = send_google(prompt, effective_transcript_path, config, recap_context_path)
                elif provider == 'Anthropic':
                    summary, stats = send_anthropic(prompt, effective_transcript_path, config, recap_context_path)
                elif provider == 'OpenAI':
                    summary, stats = send_openai(prompt, effective_transcript_path, config, recap_context_path)
                elif provider == 'Ollama':
                    summary, stats = send_ollama(prompt, effective_transcript_path, config, recap_context_path)
                else:
                    raise Exception(f"Unknown Provider: {provider}")
                break  # success — exit retry loop

            except Exception as e:
                err_str = str(e)
                is_retryable = any(code in err_str for code in RETRYABLE)
                if is_retryable and attempt < MAX_ATTEMPTS:
                    delay = RETRY_DELAYS[attempt - 1]
                    job.logs += (
                        f"\n[Retry {attempt}/{len(RETRY_DELAYS)}] Transient error, "
                        f"waiting {format_wait(delay)} before retry...\n  → {err_str[:300]}"
                    )
                    db.session.commit()
                    time.sleep(delay)
                elif is_retryable:
                    # Exhausted every retry on a known-transient error (provider
                    # overload/rate limit). This isn't a bug — raise a clean,
                    # already-diagnosed error instead of letting the original
                    # exception propagate as a raw traceback.
                    total_wait = format_wait(sum(RETRY_DELAYS))
                    raise SummaryGenerationError(
                        f"{provider} is still reporting a transient error after {MAX_ATTEMPTS} attempts "
                        f"(~{total_wait} of retries spread out). This is usually provider-side overload/rate "
                        f"limiting, not a bug — it should resolve on its own; try regenerating later.\n"
                        f"  Last error: {err_str[:300]}"
                    ) from None
                else:
                    # Not a known-transient error — let it propagate as-is so
                    # the real cause (and traceback) is preserved for debugging.
                    raise

        target_tz_str = os.environ.get('TZ', 'UTC')
        try:
            local_tz = pytz.timezone(target_tz_str)
            utc_dt = session.session_date.replace(tzinfo=pytz.utc)
            local_dt = utc_dt.astimezone(local_tz)
            formatted_date = local_dt.strftime("%B %-d, %Y")
        except Exception as e:
            logging.error(f"Timezone error: {e}")
            formatted_date = session.session_date.strftime("%B %d, %Y")

        tokens = stats['tokens']
        transcription_line = build_transcription_line(session, transcript_path)
        header = (
            f"## {formatted_date} Session Recap\n\n"
            f"🤖 LLM Provider: `{stats['provider']}`\n"
            f"📋 Model: `{stats['model']}`\n"
            f"{transcription_line}"
            f"⌚ API time: `{format_duration(stats['duration'])}`\n"
            f"🧾 Tokens: `{tokens['prompt']} in | {tokens['completion']} out | {tokens['total']} total`\n\n"
        )

        raw_content = header + summary
        final_content = clean_markdown(raw_content)

        recap_path = os.path.join(session.directory_path, "session_recap.txt")
        with open(recap_path, 'w', encoding='utf-8') as f:
            f.write(final_content)

        session.summary_text = final_content
        db.session.commit()

        job.logs += "\nSummary generated successfully."

        if post_to_discord_enabled:
            if session.campaign.discord_webhook:
                job.logs += "\nSending to Discord..."
                send_discord(final_content, session.campaign.discord_webhook, formatted_date, session.id)
                job.logs += " Sent."
            else:
                job.logs += "\nDiscord Webhook not configured. Skipping."
        else:
            job.logs += "\nDiscord posting skipped (Generation Only)."

    except Exception as e:
        job.logs += f"\nLLM Error: {str(e)}"
        raise e

    finally:
        if recap_context_path and os.path.exists(recap_context_path):
            try:
                os.unlink(recap_context_path)
            except Exception:
                pass
        if effective_transcript_path and effective_transcript_path != transcript_path:
            try:
                os.unlink(effective_transcript_path)
            except Exception:
                pass

def run_discord_post(job, config):
    session = Session.query.get(job.session_id)

    if not session.summary_text:
        recap_path = os.path.join(session.directory_path, "session_recap.txt")
        if os.path.exists(recap_path):
            with open(recap_path, 'r', encoding='utf-8') as f:
                session.summary_text = f.read()
        else:
            raise Exception("No summary text found to post.")

    if not session.campaign.discord_webhook:
        raise Exception("No Discord Webhook configured for this campaign.")

    target_tz_str = os.environ.get('TZ', 'UTC')
    try:
        local_tz = pytz.timezone(target_tz_str)
        utc_dt = session.session_date.replace(tzinfo=pytz.utc)
        formatted_date = utc_dt.astimezone(local_tz).strftime("%B %-d, %Y")
    except Exception:
        formatted_date = session.session_date.strftime("%B %d, %Y")

    job.logs += f"\nPosting existing summary to Discord..."
    send_discord(session.summary_text, session.campaign.discord_webhook, formatted_date, session.id)
    job.logs += " Sent."