import threading
import logging
import os
import zipfile
import shutil
import pytz
import re
import requests
import time
import markdown
import bcrypt
import json
from datetime import datetime, timedelta
from functools import wraps
from werkzeug.utils import secure_filename
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, send_file, Response
from sqlalchemy import func, case
from config import load_config, save_config
from database import init_db, db
from models import Campaign, Session, Job, Transcript, LLMLog, DiscordLog
from worker import JobManager, CHECKLIST_MARKER
from model_validation import validate_whisper_model
import exports
from urllib.parse import urlparse, urljoin
from types import SimpleNamespace

# Configure Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

app = Flask(__name__)
app_config = load_config()
app.secret_key = app_config.get('flask_secret_key', 'fallback_dev_key_if_config_fails')

APP_VERSION = '4.3.18'

def apply_transcript_options(text, campaign, session=None):
    """
    Apply transcript processing options, with session-level overrides
    taking precedence over campaign settings when set.
    """
    if not text:
        return text

    # Resolve effective values: session override > campaign setting
    if session is not None:
        effective_map       = session.effective_username_map()
        remove_timestamps   = session.effective_remove_timestamps()
        consolidate_lines   = session.effective_consolidate_lines()
    else:
        effective_map       = campaign.username_map if campaign else None
        remove_timestamps   = campaign.transcript_remove_timestamps if campaign else False
        consolidate_lines   = campaign.transcript_consolidate_lines if campaign else False

    # 1. Username renaming
    if effective_map:
        try:
            umap = json.loads(effective_map)
            for discord_name, display_name in umap.items():
                if discord_name and display_name:
                    text = re.sub(
                        r'(?m)^(\[\d{2}:\d{2}:\d{2}\]\s*)?' + re.escape(discord_name) + r'(?=:)',
                        lambda m: (m.group(1) or '') + display_name,
                        text
                    )
        except Exception:
            pass

    # 2. Remove timestamps
    if remove_timestamps:
        text = re.sub(r'^\[\d{2}:\d{2}:\d{2}\]\s*', '', text, flags=re.MULTILINE)

    # 3. Consolidate consecutive lines by speaker
    if consolidate_lines:
        speaker_re = re.compile(r'^(?:\[\d{2}:\d{2}:\d{2}\]\s*)?([^:\n]+):\s*(.*)')
        lines = text.split('\n')
        consolidated = []
        cur_speaker = None
        cur_parts = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                if cur_speaker and cur_parts:
                    consolidated.append(f'{cur_speaker}: ' + ' '.join(cur_parts))
                    cur_speaker = None
                    cur_parts = []
                consolidated.append('')
                continue

            m = speaker_re.match(stripped)
            if m:
                speaker, content = m.group(1).strip(), m.group(2).strip()
                if speaker == cur_speaker:
                    if content:
                        cur_parts.append(content)
                else:
                    if cur_speaker and cur_parts:
                        consolidated.append(f'{cur_speaker}: ' + ' '.join(cur_parts))
                    cur_speaker = speaker
                    cur_parts = [content] if content else []
            else:
                if cur_speaker and cur_parts:
                    consolidated.append(f'{cur_speaker}: ' + ' '.join(cur_parts))
                    cur_speaker = None
                    cur_parts = []
                consolidated.append(line)

        if cur_speaker and cur_parts:
            consolidated.append(f'{cur_speaker}: ' + ' '.join(cur_parts))

        text = '\n'.join(consolidated)

    return text

@app.template_filter('from_json')
def from_json_filter(value):
    """Parse a JSON string in a Jinja template."""
    try:
        return json.loads(value) if value else {}
    except Exception:
        return {}
@app.context_processor
def inject_version():
    hostname = os.environ.get('HOSTNAME', 'scribble')
    container_name = hostname.capitalize()
    return dict(app_version=APP_VERSION, container_name=container_name)

@app.route('/scribble.png')
def serve_logo():
    return send_file('/app/scribble.png', mimetype='image/png')

# Initialize Database
init_db(app)

@app.context_processor
def utility_processor():
    """Inject smart path check into templates."""
    # Build archive file set once per request for the listdir fallback
    archive_dir = '/data/archive'
    try:
        archive_files = set(os.listdir(archive_dir)) if os.path.exists(archive_dir) else set()
    except Exception:
        archive_files = set()

    def folder_exists_check(path, filename=None):
        if os.path.exists(path):
            return True

        try:
            session_name = os.path.basename(path.rstrip('/'))
            if os.path.exists(os.path.join(archive_dir, session_name + ".flac.zip")): return True
            if os.path.exists(os.path.join(archive_dir, session_name + ".zip")): return True

            if filename:
                if os.path.exists(os.path.join(archive_dir, filename)): return True
                return any(f.endswith(filename) for f in archive_files)

        except Exception:
            return False

        return False

    return dict(folder_exists_check=folder_exists_check)

# --- AUTH DECORATOR ---
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('login', next=request.url))
        return f(*args, **kwargs)
    return decorated_function

@app.context_processor
def inject_config():
    return dict(
        config=load_config(),
        system_mode=os.environ.get('SCRIBBLE_MODE', 'standard')
    )

# --- Update Checker Logic ---
LATEST_VERSION_CACHE = None
CHECK_INTERVAL = 3600  # Check once per hour

def _version_check_worker():
    global LATEST_VERSION_CACHE
    while True:
        try:
            url = 'https://raw.githubusercontent.com/goose-ws/scribble/refs/heads/main/app.py'
            resp = requests.get(url, timeout=10)
            if resp.status_code == 200:
                match = re.search(r"APP_VERSION\s*=\s*['\"]([0-9.]+)['\"]", resp.text)
                if match:
                    LATEST_VERSION_CACHE = match.group(1)
        except Exception:
            pass
        time.sleep(CHECK_INTERVAL)

_version_thread = threading.Thread(target=_version_check_worker, daemon=True)
_version_thread.start()

@app.context_processor
def inject_update_status():
    remote_ver = LATEST_VERSION_CACHE
    is_update = bool(remote_ver and remote_ver != APP_VERSION)
    return dict(update_available=is_update, latest_version=remote_ver)

def parse_llm_stats(summary_text):
    stats = {}
    if not summary_text:
        return stats

    patterns = {
        'provider': r'🤖 LLM Provider: `(.*?)`',
        'model': r'📋 Model: `(.*?)`',
        'api_time': r'⌚ API time: `(.*?)`',
        'tokens': r'🧾 Tokens: `(.*?)`'
    }

    for key, pattern in patterns.items():
        match = re.search(pattern, summary_text)
        if match:
            val = match.group(1)
            if key == 'tokens':
                try:
                    val = re.sub(r'\d+', lambda m: "{:,}".format(int(m.group(0))), val)
                except Exception:
                    pass
            stats[key] = val

    return stats

def parse_transcription_metrics(job_logs, transcripts):
    metrics = {}
    if not job_logs:
        return metrics

    start_pattern = r'\[(\d{2}:\d{2}:\d{2})\] Transcribing: .*? \(User: (.*?)\)'
    end_pattern = r'\[(\d{2}:\d{2}:\d{2})\] - Completed (.*?)[:\.]'

    starts = {}

    for line in job_logs.split('\n'):
        start_match = re.search(start_pattern, line)
        if start_match:
            time_str, username = start_match.groups()
            starts[username] = datetime.strptime(time_str, '%H:%M:%S')
            if username not in metrics:
                metrics[username] = {'duration': '?', 'words': 0}
            continue

        end_match = re.search(end_pattern, line)
        if end_match and starts:
            current_user = list(starts.keys())[-1]
            time_str = end_match.group(1)
            end_time = datetime.strptime(time_str, '%H:%M:%S')
            start_time = starts[current_user]

            delta = end_time - start_time
            if delta.total_seconds() < 0:
                delta += timedelta(hours=24)
            metrics[current_user]['duration'] = str(delta)
            del starts[current_user]

    for username, content in transcripts.items():
        if username not in metrics:
            metrics[username] = {'duration': 'N/A'}
        metrics[username]['words'] = len(content.split())

    return metrics

def parse_integrations_status(job_logs):
    status = {
        'discord_sent': False,
        'scripts': []
    }
    if not job_logs:
        return status

    if "Sending to Discord... Sent." in job_logs:
        status['discord_sent'] = True

    script_pattern = r'(Finished|Failed): (.*?) \((.*?)\)'
    for line in job_logs.split('\n'):
        match = re.search(script_pattern, line)
        if match:
            state, name, outcome = match.groups()
            status['scripts'].append({
                'name': name,
                'success': state == 'Finished',
                'detail': outcome
            })

    return status

def get_campaign_stats():
    """Return per-campaign metrics dict: session count + per-user session appearances and word counts."""
    all_campaigns = Campaign.query.all()

    if not all_campaigns:
        return all_campaigns, {}

    # Single query for all sessions
    all_sessions = Session.query.all()
    sessions_by_campaign = {}
    session_to_campaign = {}
    for s in all_sessions:
        sessions_by_campaign.setdefault(s.campaign_id, []).append(s)
        session_to_campaign[s.id] = s.campaign_id

    # Single query for all transcripts across all sessions
    user_stats_by_campaign = {}
    if session_to_campaign:
        all_transcripts = Transcript.query.filter(
            Transcript.session_id.in_(session_to_campaign.keys())
        ).all()
        for t in all_transcripts:
            camp_id = session_to_campaign[t.session_id]
            uname = t.username or "Unknown"
            camp_map = user_stats_by_campaign.setdefault(camp_id, {})
            if uname not in camp_map:
                camp_map[uname] = {"sessions": set(), "words": 0}
            camp_map[uname]["sessions"].add(t.session_id)
            if t.content:
                camp_map[uname]["words"] += len(t.content.split())

    # Assemble final structure
    campaign_stats = {}
    for campaign in all_campaigns:
        user_stats_map = user_stats_by_campaign.get(campaign.id, {})
        sorted_users = sorted(
            [{"username": u, "session_count": len(v["sessions"]), "word_count": v["words"]}
             for u, v in user_stats_map.items()],
            key=lambda x: x["word_count"],
            reverse=True
        )
        campaign_stats[campaign.id] = {
            "campaign": campaign,
            "session_count": len(sessions_by_campaign.get(campaign.id, [])),
            "user_stats": sorted_users,
        }

    return all_campaigns, campaign_stats

# --- LOGIN ROUTES ---
@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        password = request.form.get('password')
        config = load_config()
        stored = config.get('webui_password', '')
        if stored.startswith('$2b$') or stored.startswith('$2a$'):
            # Hashed — use bcrypt
            password_valid = bcrypt.checkpw(password.encode(), stored.encode())
        else:
            # Plaintext (legacy) — compare directly, then migrate
            password_valid = (password == stored)
            if password_valid:
                config['webui_password'] = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
                save_config(config)

        if password_valid:
            session['logged_in'] = True
            flash('Logged in successfully.', 'success')
            def is_safe_url(target):
                ref_url = urlparse(request.host_url)
                test_url = urlparse(urljoin(request.host_url, target))
                return test_url.scheme in ('http', 'https') and ref_url.netloc == test_url.netloc

            next_page = request.args.get('next')
            if not next_page or not is_safe_url(next_page):
                next_page = url_for('dashboard')
            return redirect(next_page)
        else:
            flash('Invalid password.', 'error')
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.pop('logged_in', None)
    flash('Logged out.', 'info')
    return redirect(url_for('login'))

# --- PROTECTED ROUTES ---

@app.route('/')
@login_required
def dashboard():
    recent_sessions = Session.query.order_by(Session.created_at.desc()).limit(10).all()
    all_campaigns, campaign_stats = get_campaign_stats()
    return render_template('dashboard.html', sessions=recent_sessions,
                           campaigns=all_campaigns, campaign_stats=campaign_stats)

@app.route('/settings', methods=['GET', 'POST'])
@login_required
def settings():
    config = load_config()
    if request.method == 'POST':
        old_whisper_model = config.get('whisper_model')
        for key, value in request.form.items():
            # webui_password is handled explicitly below (only rehashed when
            # non-empty) — including it here would blindly overwrite the
            # stored hash with an empty string on every settings save where
            # the password field is left blank, silently "resetting" the
            # password on next restart.
            if key == 'webui_password':
                continue
            if key in config:
                if isinstance(config[key], bool):
                    config[key] = True if value == 'on' else False
                elif isinstance(config[key], int):
                    try: config[key] = int(value)
                    except: pass
                elif isinstance(config[key], float):
                    try: config[key] = float(value)
                    except: pass
                else:
                    config[key] = value

        new_password = request.form.get('webui_password', '').strip()
        if new_password:
            config['webui_password'] = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt()).decode()

        config['archive_zip'] = 'archive_zip' in request.form
        config['db_space_saver'] = 'db_space_saver' in request.form
        config['dark_mode'] = 'dark_mode' in request.form

        # Handle per-provider token costs
        llm_costs = config.get('llm_costs', {})
        for provider, key in [('Google', 'google'), ('OpenAI', 'openai'), ('Anthropic', 'anthropic'), ('Ollama', 'ollama')]:
            input_val = request.form.get(f'llm_cost_{key}_input')
            output_val = request.form.get(f'llm_cost_{key}_output')
            if provider not in llm_costs:
                llm_costs[provider] = {}
            if input_val is not None:
                try: llm_costs[provider]['input'] = float(input_val)
                except (ValueError, TypeError): pass
            if output_val is not None:
                try: llm_costs[provider]['output'] = float(output_val)
                except (ValueError, TypeError): pass
        config['llm_costs'] = llm_costs

        # Validate a changed Whisper model before accepting it. A model that
        # definitely won't load is reverted to the previous value; if we simply
        # can't check (e.g. Hugging Face unreachable) it is saved with a warning.
        settings_message = 'Settings saved successfully!'
        new_whisper_model = (config.get('whisper_model') or '').strip()
        config['whisper_model'] = new_whisper_model or old_whisper_model
        if config['whisper_model'] != old_whisper_model:
            status, msg = validate_whisper_model(config['whisper_model'], config.get('hf_token'))
            if status == 'invalid':
                rejected = config['whisper_model']
                config['whisper_model'] = old_whisper_model
                settings_message = None
                flash(f"Whisper model '{rejected}' was not saved: {msg} "
                      f"Other settings were saved; the model is still '{old_whisper_model}'.", 'error')
            elif status == 'unverified':
                flash(f"Whisper model saved, but could not be verified: {msg}", 'warning')

        save_config(config)
        if settings_message:
            flash(settings_message, 'success')
        return redirect(url_for('settings'))

    return render_template('settings.html', config=config)

@app.route('/settings/toggle_dark_mode', methods=['POST'])
@login_required
def toggle_dark_mode():
    config = load_config()
    config['dark_mode'] = not config.get('dark_mode', False)
    save_config(config)
    return redirect(request.referrer or url_for('dashboard'))

@app.route('/campaigns', methods=['GET', 'POST'])
@login_required
def campaigns():
    scripts_dir = '/data/scripts'
    if not os.path.exists(scripts_dir):
        os.makedirs(scripts_dir)

    available_scripts = [f for f in os.listdir(scripts_dir)
                        if os.path.isfile(os.path.join(scripts_dir, f))]

    if request.method == 'POST':
        name = request.form.get('name')
        if not name:
            flash('Campaign Name is required.', 'error')
            return redirect(url_for('campaigns'))

        new_whisper_model = (request.form.get('whisper_model') or '').strip()
        if new_whisper_model:
            status, msg = validate_whisper_model(new_whisper_model, load_config().get('hf_token'))
            if status == 'invalid':
                flash(f"Campaign not created. Whisper model '{new_whisper_model}': {msg}", 'error')
                return redirect(url_for('campaigns'))
            elif status == 'unverified':
                flash(f"Whisper model could not be verified: {msg}", 'warning')

        selected_scripts = request.form.getlist('scripts')
        script_paths_str = ",".join(selected_scripts)

        # Handle LLM overrides
        llm_prov = request.form.get('llm_provider') or None

        llm_mod = request.form.get('llm_model')
        if not llm_mod: llm_mod = None

        def _nstr(val): return val.strip() if val and val.strip() else None
        def _nint(val):
            try: return int(val) if val and val.strip() else None
            except (ValueError, TypeError): return None
        def _nfloat(val):
            try: return float(val) if val and val.strip() else None
            except (ValueError, TypeError): return None

        new_campaign = Campaign(
            name=name,
            discord_webhook=request.form.get('discord_webhook'),
            system_prompt=request.form.get('system_prompt'),
            script_paths=script_paths_str,
            recap_context_enabled='recap_context_enabled' in request.form,
            recap_context_count=int(request.form.get('recap_context_count') or 3),
            llm_provider=llm_prov,
            llm_model=llm_mod,
            llm_input_cost=_nfloat(request.form.get('llm_input_cost')),
            llm_output_cost=_nfloat(request.form.get('llm_output_cost')),
            whisper_model=_nstr(request.form.get('whisper_model')),
            whisper_threads=_nint(request.form.get('whisper_threads')),
            whisper_batch_size=_nint(request.form.get('whisper_batch_size')),
            whisper_beam_size=_nint(request.form.get('whisper_beam_size')),
            whisper_compute_type=_nstr(request.form.get('whisper_compute_type')),
            whisper_language=_nstr(request.form.get('whisper_language')),
            whisper_initial_prompt=_nstr(request.form.get('whisper_initial_prompt')),
            vad_method=_nstr(request.form.get('vad_method')),
            vad_onset=_nfloat(request.form.get('vad_onset')),
            vad_offset=_nfloat(request.form.get('vad_offset')),
        )
        try:
            db.session.add(new_campaign)
            db.session.commit()
            flash(f'Campaign "{name}" created!', 'success')
        except Exception as e:
            db.session.rollback()
            flash(f'Error creating campaign: {e}', 'error')

        return redirect(url_for('campaigns'))

    all_campaigns, campaign_stats = get_campaign_stats()
    return render_template('campaigns.html',
                         campaigns=all_campaigns,
                         available_scripts=available_scripts,
                         campaign_stats=campaign_stats)

@app.route('/campaigns/edit/<int:id>', methods=['GET', 'POST'])
@login_required
def edit_campaign(id):
    campaign = Campaign.query.get_or_404(id)

    scripts_dir = '/data/scripts'
    if not os.path.exists(scripts_dir):
        os.makedirs(scripts_dir)

    available_scripts = [f for f in os.listdir(scripts_dir)
                        if os.path.isfile(os.path.join(scripts_dir, f))]

    current_scripts = campaign.script_paths.split(',') if campaign.script_paths else []

    if request.method == 'POST':
        new_whisper_model = (request.form.get('whisper_model') or '').strip()
        if new_whisper_model and new_whisper_model != (campaign.whisper_model or ''):
            status, msg = validate_whisper_model(new_whisper_model, load_config().get('hf_token'))
            if status == 'invalid':
                flash(f"Campaign not updated. Whisper model '{new_whisper_model}': {msg}", 'error')
                return redirect(url_for('edit_campaign', id=id))
            elif status == 'unverified':
                flash(f"Whisper model could not be verified: {msg}", 'warning')

        campaign.name = request.form.get('name')
        campaign.discord_webhook = request.form.get('discord_webhook')
        campaign.system_prompt = request.form.get('system_prompt')

        selected_scripts = request.form.getlist('scripts')
        campaign.script_paths = ",".join(selected_scripts)

        campaign.recap_context_enabled = 'recap_context_enabled' in request.form
        campaign.recap_context_count = int(request.form.get('recap_context_count') or 3)

        # Handle LLM overrides
        llm_prov = request.form.get('llm_provider')
        campaign.llm_provider = llm_prov or None

        llm_mod = request.form.get('llm_model')
        campaign.llm_model = llm_mod if llm_mod else None

        def _nstr(val): return val.strip() if val and val.strip() else None
        def _nint(val):
            try: return int(val) if val and val.strip() else None
            except (ValueError, TypeError): return None
        def _nfloat(val):
            try: return float(val) if val and val.strip() else None
            except (ValueError, TypeError): return None

        campaign.llm_input_cost        = _nfloat(request.form.get('llm_input_cost'))
        campaign.llm_output_cost       = _nfloat(request.form.get('llm_output_cost'))
        campaign.whisper_model         = _nstr(request.form.get('whisper_model'))
        campaign.whisper_threads       = _nint(request.form.get('whisper_threads'))
        campaign.whisper_batch_size    = _nint(request.form.get('whisper_batch_size'))
        campaign.whisper_beam_size     = _nint(request.form.get('whisper_beam_size'))
        campaign.whisper_compute_type  = _nstr(request.form.get('whisper_compute_type'))
        campaign.whisper_language      = _nstr(request.form.get('whisper_language'))
        campaign.whisper_initial_prompt = _nstr(request.form.get('whisper_initial_prompt'))
        cond = request.form.get('whisper_condition_on_previous_text')
        if cond == 'true':
            campaign.whisper_condition_on_previous_text = True
        elif cond == 'false':
            campaign.whisper_condition_on_previous_text = False
        else:
            campaign.whisper_condition_on_previous_text = None
        campaign.whisper_compression_ratio_threshold = _nfloat(request.form.get('whisper_compression_ratio_threshold'))
        campaign.whisper_no_speech_threshold = _nfloat(request.form.get('whisper_no_speech_threshold'))

        campaign.vad_min_silence_ms = _nfloat(request.form.get('vad_min_silence_ms'))
        campaign.vad_max_speech_s = _nfloat(request.form.get('vad_max_speech_s'))
        campaign.vad_method            = _nstr(request.form.get('vad_method'))
        campaign.vad_onset             = _nfloat(request.form.get('vad_onset'))
        campaign.vad_offset            = _nfloat(request.form.get('vad_offset'))

        # Transcript processing options
        discord_names   = request.form.getlist('umap_discord')
        display_names   = request.form.getlist('umap_display')
        umap = {d.strip(): n.strip() for d, n in zip(discord_names, display_names) if d.strip()}
        campaign.username_map = json.dumps(umap) if umap else None
        campaign.transcript_remove_timestamps = 'transcript_remove_timestamps' in request.form
        campaign.transcript_consolidate_lines = 'transcript_consolidate_lines' in request.form

        should_be_default = 'is_default' in request.form

        if should_be_default:
            Campaign.query.filter(Campaign.id != campaign.id).update({Campaign.is_default: False})
            campaign.is_default = True
        else:
            campaign.is_default = False

        try:
            db.session.commit()
            flash(f'Campaign "{campaign.name}" updated!', 'success')
            return redirect(url_for('campaigns'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error updating campaign: {e}', 'error')

    return render_template('edit_campaign.html',
                         campaign=campaign,
                         available_scripts=available_scripts,
                         current_scripts=current_scripts)

@app.route('/campaigns/set_default/<int:campaign_id>', methods=['POST'])
@login_required
def set_default_campaign(campaign_id):
    Campaign.query.update({Campaign.is_default: False})
    camp = Campaign.query.get_or_404(campaign_id)
    camp.is_default = True

    db.session.commit()
    flash(f'"{camp.name}" is now the default campaign.', 'success')
    return redirect(url_for('campaigns'))

@app.route('/campaigns/delete/<int:id>', methods=['POST'])
@login_required
def delete_campaign(id):
    campaign = Campaign.query.get_or_404(id)
    try:
        db.session.delete(campaign)
        db.session.commit()
        flash(f'Campaign "{campaign.name}" deleted.', 'info')
    except Exception as e:
        flash(f'Error deleting campaign: {e}', 'error')
    return redirect(url_for('campaigns'))

# --- UPLOAD & PROCESSING LOGIC ---

def parse_session_date(info_path):
    utc_date = datetime.utcnow()
    try:
        with open(info_path, 'r') as f:
            for line in f:
                if "Start time:" in line:
                    time_str = line.split("Start time:", 1)[1].strip()
                    time_str = time_str.replace('Z', '+00:00')
                    utc_date = datetime.fromisoformat(time_str)
                    break
    except Exception as e:
        logging.error(f"Error parsing info.txt: {e}")
        return utc_date, "Unknown Date"

    target_tz = os.environ.get('TZ', 'UTC')
    try:
        local_tz = pytz.timezone(target_tz)
        local_date = utc_date.astimezone(local_tz)
        return utc_date, local_date.strftime('%Y-%m-%d %H:%M:%S')
    except Exception as e:
        logging.error(f"Timezone conversion error: {e}")
        return utc_date, str(utc_date)

@app.route('/campaigns/<int:campaign_id>')
@login_required
def campaign_detail(campaign_id):
    campaign = Campaign.query.get_or_404(campaign_id)
    sessions = Session.query.filter_by(campaign_id=campaign.id).order_by(Session.session_number.desc(), Session.created_at.desc()).all()

    total_words = 0
    total_in = 0
    total_out = 0
    total_combined = 0
    total_cost = 0.0
    discord_count = 0
    discord_errors = 0

    session_ids = [s.id for s in sessions]
    if session_ids:
        logs = DiscordLog.query.filter(DiscordLog.session_id.in_(session_ids)).all()
        discord_count = len(logs)
        discord_errors = sum(1 for log in logs if log.http_status not in [200, 201, 204])

    for s in sessions:
        if s.transcript_text:
            total_words += len(s.transcript_text.split())

        stats = parse_llm_stats(s.summary_text)
        token_str = stats.get('tokens', '')

        if token_str:
            match = re.search(r'([\d,]+)\s+in\s*\|\s*([\d,]+)\s+out\s*\|\s*([\d,]+)\s+total', token_str)
            if match:
                try:
                    in_tok  = int(match.group(1).replace(',', ''))
                    out_tok = int(match.group(2).replace(',', ''))
                    total_in       += in_tok
                    total_out      += out_tok
                    total_combined += int(match.group(3).replace(',', ''))

                    from config import get_effective_config
                    app_config = load_config()
                    eff = get_effective_config(app_config, s.campaign)
                    total_cost += (in_tok  * eff.get('llm_input_cost',  0.0) / 1_000_000 +
                                   out_tok * eff.get('llm_output_cost', 0.0) / 1_000_000)
                except Exception:
                    pass

    player_counts = dict(db.session.query(Transcript.session_id, func.count(Transcript.id))
                         .filter(Transcript.session_id.in_(session_ids)).group_by(Transcript.session_id).all()) if session_ids else {}
    export_sessions = [{
        'id': s.id,
        'number': s.session_number,
        'date': s.local_time_str or 'Unknown Date',
        'words': len(s.transcript_text.split()) if s.transcript_text else 0,
        'has_transcript': bool(s.transcript_text),
        'has_recap': bool(s.summary_text),
        'players': player_counts.get(s.id, 0),
    } for s in sorted(sessions, key=lambda x: (x.session_number or 0, x.session_date, x.id))]

    return render_template('campaign_detail.html',
                           campaign=campaign,
                           export_sessions=export_sessions,
                           sessions=sessions,
                           total_words="{:,}".format(total_words),
                           total_in="{:,}".format(total_in),
                           total_out="{:,}".format(total_out),
                           total_combined="{:,}".format(total_combined),
                           total_cost="{:,.4f}".format(total_cost),
                           discord_count=discord_count,
                           discord_errors=discord_errors)

@app.route('/campaigns/<int:campaign_id>/download_pdf/<doc_type>')
@login_required
def download_campaign_pdf(campaign_id, doc_type):
    """Legacy one-click PDF of every session. Kept so old links keep working;
    the campaign page now uses the background export flow below."""
    if doc_type not in ('transcript', 'recap'):
        return "Invalid document type", 400
    campaign = Campaign.query.get_or_404(campaign_id)
    ids = [r.id for r in db.session.query(Session.id).filter_by(campaign_id=campaign.id)]
    result = exports.run_sync(app, campaign.id, campaign.name, ids, [doc_type], 'pdf')
    if result['status'] != 'done':
        return f"Error generating PDF: {result['error'] or result['status']}", 500
    job = exports.get_job(result['id'])
    return send_file(job['path'], mimetype='application/pdf', as_attachment=True, download_name=job['filename'])


@app.route('/campaigns/<int:campaign_id>/export', methods=['POST'])
@login_required
def start_campaign_export(campaign_id):
    """Start a background export. Body: {session_ids: [...], content: [...], format: 'pdf'|'md'|'txt'|'zip'}"""
    campaign = Campaign.query.get_or_404(campaign_id)
    data = request.get_json(silent=True) or {}

    fmt = data.get('format', 'pdf')
    if fmt not in exports.FORMATS:
        return jsonify({'error': 'Unknown format.'}), 400

    content = [c for c in exports.CONTENT_TYPES if c in (data.get('content') or [])]
    if fmt != 'zip':
        content = [c for c in content if c != 'players']   # per-player files only make sense in a ZIP
    if not content:
        return jsonify({'error': 'Choose at least one thing to export.'}), 400

    valid = {r.id for r in db.session.query(Session.id).filter_by(campaign_id=campaign.id)}
    requested = []
    for i in (data.get('session_ids') or []):
        try:
            requested.append(int(i))
        except (TypeError, ValueError):
            continue
    ids = [i for i in dict.fromkeys(requested) if i in valid]
    if not ids:
        return jsonify({'error': 'Select at least one session.'}), 400

    export_id = exports.start_export(app, campaign.id, campaign.name, ids, content, fmt)
    return jsonify({'export_id': export_id})


def _export_json(snap):
    snap = dict(snap)
    if snap['status'] == 'done':
        snap['download_url'] = url_for('download_export', export_id=snap['id'])
    return snap


@app.route('/exports/<export_id>/status')
@login_required
def export_status(export_id):
    job = exports.get_job(export_id)
    if not job:
        return jsonify({'status': 'expired', 'error': 'This export has expired. Please run it again.'}), 404
    return jsonify(_export_json(exports.snapshot(job)))


@app.route('/exports/<export_id>/download')
@login_required
def download_export(export_id):
    job = exports.get_job(export_id)
    if not job or job['status'] != 'done' or not job['path'] or not os.path.exists(job['path']):
        return "This export has expired. Please run it again.", 404
    return send_file(job['path'], as_attachment=True, download_name=job['filename'])


@app.route('/exports/<export_id>/cancel', methods=['POST'])
@login_required
def cancel_export(export_id):
    return jsonify({'cancelled': exports.cancel(export_id)})


@app.route('/campaigns/<int:campaign_id>/exports')
@login_required
def campaign_exports(campaign_id):
    Campaign.query.get_or_404(campaign_id)
    return jsonify([_export_json(s) for s in exports.jobs_for_campaign(campaign_id)])

def renumber_campaign_sessions(campaign_id):
    """Recompute session_number for every session in a campaign.
    Unknown-date sessions → 0. Dated sessions → 1, 2, 3 … in ascending date order.
    Multiple unknown-date sessions all receive 0."""
    sessions = Session.query.filter_by(campaign_id=campaign_id).all()
    unknown = [s for s in sessions if s.local_time_str == 'Unknown Date']
    dated   = sorted([s for s in sessions if s.local_time_str != 'Unknown Date'],
                     key=lambda s: s.session_date)
    for s in unknown:
        s.session_number = 0
    for i, s in enumerate(dated, start=1):
        s.session_number = i
    db.session.commit()

@app.route('/upload', methods=['GET', 'POST'])
@login_required
def upload():
    if request.method == 'GET':
        campaigns = Campaign.query.all()
        default_campaign_id = next((c.id for c in campaigns if c.is_default), None)
        return render_template('upload.html',
                               campaigns=campaigns,
                               default_campaign_id=default_campaign_id)

    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400

    file = request.files['file']
    campaign_id = request.form.get('campaign_id')

    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400

    if not campaign_id:
        return jsonify({'error': 'No campaign selected'}), 400

    if file:
        # Checkbox on the upload form. A missing field (older clients) means "start".
        start_processing = request.form.get('start_processing', 'on') == 'on'
        filename = secure_filename(file.filename)
        upload_id = datetime.now().strftime('%Y%m%d_%H%M%S')
        upload_dir = os.path.join('/data/input', upload_id)
        os.makedirs(upload_dir, exist_ok=True)

        file_path = os.path.join(upload_dir, filename)

        try:
            file.save(file_path)
            is_flac = filename.lower().endswith('.flac')

            if is_flac:
                now_utc = datetime.utcnow()
                info_path = os.path.join(upload_dir, 'info.txt')
                with open(info_path, 'w') as f:
                    f.write(f"Start time: {now_utc.strftime('%Y-%m-%dT%H:%M:%S')}+00:00\n")
                session_date_utc, local_time_str = parse_session_date(info_path)
            else:
                if not zipfile.is_zipfile(file_path): raise Exception("Not a zip.")
                with zipfile.ZipFile(file_path, 'r') as z: z.extractall(upload_dir)
                info_path = os.path.join(upload_dir, 'info.txt')
                session_date_utc, local_time_str = parse_session_date(info_path)

            # Override date if the user supplied one on the upload form
            manual_date_raw = request.form.get('session_date', '').strip()
            if manual_date_raw:
                try:
                    naive_dt = datetime.strptime(manual_date_raw, '%Y-%m-%dT%H:%M')
                    target_tz = os.environ.get('TZ', 'UTC')
                    try:
                        local_tz = pytz.timezone(target_tz)
                        local_dt = local_tz.localize(naive_dt)
                        session_date_utc = local_dt.astimezone(pytz.utc).replace(tzinfo=None)
                    except Exception:
                        session_date_utc = naive_dt
                    local_time_str = naive_dt.strftime('%Y-%m-%d %H:%M:%S')
                except ValueError:
                    pass

            new_session = Session(
                campaign_id=campaign_id,
                session_number=0,
                session_date=session_date_utc,
                local_time_str=local_time_str,
                original_filename=filename,
                directory_path=upload_dir,
                status="Processing" if start_processing else "Uploaded"
            )

            db.session.add(new_session)
            db.session.commit()

            renumber_campaign_sessions(campaign_id)

            if start_processing:
                initial_job = Job(session_id=new_session.id, step="transcribe", status="pending", logs="Job queued.")
                db.session.add(initial_job)
                db.session.commit()
                return jsonify({'success': True, 'redirect': url_for('dashboard')})

            # Not started: land on the session page so settings (e.g. the Whisper
            # model) can be adjusted, then start from Session Actions.
            return jsonify({'success': True, 'redirect': url_for('session_detail', session_id=new_session.id)})

        except Exception as e:
            logging.error(f"Upload failed: {e}")
            if os.path.exists(upload_dir): shutil.rmtree(upload_dir)
            return jsonify({'error': str(e)}), 500

@app.route('/session/<int:session_id>/save_settings', methods=['POST'])
@login_required
def save_session_settings(session_id):
    session_obj = Session.query.get_or_404(session_id)
    campaign = session_obj.campaign

    # --- System Prompt ---
    submitted_prompt = request.form.get('session_prompt', '').strip()
    if not submitted_prompt or submitted_prompt == (campaign.system_prompt or '').strip():
        session_obj.session_prompt = None   # identical to campaign → inherit
    else:
        session_obj.session_prompt = submitted_prompt

    # --- Username Map (built from umap_discord / umap_display row pairs) ---
    discord_names = request.form.getlist('umap_discord')
    display_names = request.form.getlist('umap_display')
    umap = {d.strip(): v.strip() for d, v in zip(discord_names, display_names)
            if d.strip() and v.strip()}

    if umap:
        submitted_map = json.dumps(umap, ensure_ascii=False)
        # If identical to the campaign map, treat as inherit
        try:
            campaign_map = json.loads(campaign.username_map) if campaign.username_map else {}
        except Exception:
            campaign_map = {}
        session_obj.session_username_map = None if umap == campaign_map else submitted_map
    else:
        session_obj.session_username_map = None

    # --- Tri-state selects (inherit / on / off) ---
    for field in ('session_remove_timestamps', 'session_consolidate_lines'):
        val = request.form.get(field, 'inherit')
        if val == 'on':
            setattr(session_obj, field, True)
        elif val == 'off':
            setattr(session_obj, field, False)
        else:
            setattr(session_obj, field, None)

    # --- Whisper model override (blank = inherit campaign/global) ---
    submitted_whisper = (request.form.get('session_whisper_model') or '').strip()
    if not submitted_whisper:
        session_obj.session_whisper_model = None
    elif submitted_whisper != (session_obj.session_whisper_model or ''):
        status, msg = validate_whisper_model(submitted_whisper, load_config().get('hf_token'))
        if status == 'invalid':
            flash(f"Whisper model '{submitted_whisper}' was not saved: {msg} "
                  f"Other session settings were saved.", 'error')
        else:
            session_obj.session_whisper_model = submitted_whisper
            if status == 'unverified':
                flash(f"Whisper model saved, but could not be verified: {msg}", 'warning')

    db.session.commit()
    flash('Session settings saved.', 'success')
    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/session/<int:session_id>/update_date', methods=['POST'])
@login_required
def update_session_date(session_id):
    session_obj = Session.query.get_or_404(session_id)
    try:
        raw = request.form.get('session_date', '').strip()
        # Accept "YYYY-MM-DDThh:mm" from datetime-local input
        naive_dt = datetime.strptime(raw, '%Y-%m-%dT%H:%M')
        target_tz = os.environ.get('TZ', 'UTC')
        try:
            local_tz = pytz.timezone(target_tz)
            local_dt = local_tz.localize(naive_dt)
            utc_dt = local_dt.astimezone(pytz.utc).replace(tzinfo=None)
            display_str = naive_dt.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            utc_dt = naive_dt
            display_str = naive_dt.strftime('%Y-%m-%d %H:%M:%S')

        session_obj.session_date = utc_dt
        session_obj.local_time_str = display_str
        db.session.commit()
        renumber_campaign_sessions(session_obj.campaign_id)
        flash('Session date updated.', 'success')
    except (ValueError, TypeError):
        flash('Invalid date format.', 'error')

    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/api/session/<int:session_id>/jobs')
@login_required
def api_session_jobs(session_id):
    session_obj = Session.query.get_or_404(session_id)
    jobs = Job.query.filter_by(session_id=session_id).order_by(Job.created_at.asc()).all()

    def fmt_duration(job):
        if job.created_at and job.updated_at:
            secs = int((job.updated_at - job.created_at).total_seconds())
            return f"{secs // 60}m {secs % 60}s" if secs >= 60 else f"{secs}s"
        return "—"

    return jsonify({
        'session_status': session_obj.status,
        'jobs': [{
            'id': j.id,
            'step': j.step,
            'status': j.status,
            'logs': j.logs or '',
            'duration': fmt_duration(j),
            'created_at': (j.created_at.isoformat() + 'Z') if j.created_at else None,
            'updated_at': (j.updated_at.isoformat() + 'Z') if j.updated_at else None
        } for j in jobs]
    })

@app.route('/api/metrics')
@login_required
def api_metrics():
    period = request.args.get('period', '7d')
    now = datetime.utcnow()

    if period == '24h': start_date = now - timedelta(hours=24)
    elif period == '7d': start_date = now - timedelta(days=7)
    elif period == '30d': start_date = now - timedelta(days=30)
    elif period == '365d': start_date = now - timedelta(days=365)
    elif period == 'all': start_date = datetime(1970, 1, 1)
    else: start_date = now - timedelta(days=7)

    total_campaigns = Campaign.query.count()

    recaps_count = Session.query.filter(
        Session.summary_text != None,
        Session.created_at >= start_date
    ).count()

    logs_query = LLMLog.query.filter(LLMLog.request_timestamp >= start_date)

    stats = logs_query.with_entities(
        func.count(LLMLog.id).label('total_calls'),
        func.sum(LLMLog.total_tokens).label('total_tokens'),
        func.sum(LLMLog.cost).label('total_cost'),
        func.avg(LLMLog.duration_seconds).label('avg_latency')
    ).first()

    provider_stats = logs_query.with_entities(
        LLMLog.provider,
        func.count(LLMLog.id).label('count'),
        func.sum(LLMLog.cost).label('cost')
    ).group_by(LLMLog.provider).all()

    model_stats = logs_query.with_entities(
        LLMLog.model_name,
        func.count(LLMLog.id).label('count'),
        func.avg(LLMLog.duration_seconds).label('avg_latency')
    ).group_by(LLMLog.model_name).all()

    return jsonify({
        'campaigns': total_campaigns,
        'recaps': recaps_count,
        'calls': stats.total_calls or 0,
        'tokens': stats.total_tokens or 0,
        'cost': round(stats.total_cost or 0.0, 4),
        'avg_latency': round(stats.avg_latency or 0.0, 2),
        'providers': [{'name': p[0], 'count': p[1], 'cost': round(p[2] or 0, 4)} for p in provider_stats],
        'models': [{'name': m[0], 'count': m[1], 'latency': round(m[2] or 0, 2)} for m in model_stats]
    })

@app.route('/session/<int:session_id>')
@login_required
def session_detail(session_id):
    session_obj = Session.query.get_or_404(session_id)
    jobs = Job.query.filter_by(session_id=session_obj.id).order_by(Job.created_at.asc()).all()

    job_durations = {}
    for job in jobs:
        if job.status in ['completed', 'error'] and job.updated_at and job.created_at:
            delta = job.updated_at - job.created_at
        elif job.status in ['processing', 'cancelling'] and job.created_at:
            delta = datetime.utcnow() - job.created_at
        else:
            delta = timedelta(seconds=0)

        total_seconds = int(delta.total_seconds())
        m, s = divmod(total_seconds, 60)
        h, m = divmod(m, 60)
        job_durations[job.id] = "{:02d}:{:02d}:{:02d}".format(h, m, s)

    transcript_text = session_obj.transcript_text
    if not transcript_text:
        transcript_path = os.path.join(session_obj.directory_path, "session_transcript.txt")
        if os.path.exists(transcript_path):
            with open(transcript_path, 'r', encoding='utf-8', errors='replace') as f:
                transcript_text = f.read()

    user_transcripts = {t.username: t.content for t in session_obj.transcripts}

    llm_stats = parse_llm_stats(session_obj.summary_text)
    if 'tokens' not in llm_stats: llm_stats['tokens'] = None

    transcribe_jobs = [j for j in jobs if j.step == 'transcribe']
    transcribe_job = transcribe_jobs[-1] if transcribe_jobs else None

    user_metrics = {}
    if transcribe_job:
        user_metrics = parse_transcription_metrics(transcribe_job.logs, user_transcripts)

    summarize_job = next((j for j in jobs if j.step == 'summarize'), None)
    integrations = {'discord_sent': False, 'scripts': []}
    if summarize_job:
        integrations = parse_integrations_status(summarize_job.logs)

    total_seconds = 0.0
    for stats in user_metrics.values():
        d_str = stats.get('duration', '0:00:00')
        try:
            parts = d_str.split(':')
            if len(parts) == 3:
                h, m, s = map(float, parts)
                total_seconds += h*3600 + m*60 + s
        except:
            continue

    m, s = divmod(int(total_seconds), 60)
    h, m = divmod(m, 60)
    total_duration = "{:02d}:{:02d}:{:02d}".format(h, m, s)

    total_words = 0
    if transcript_text:
        total_words = len(transcript_text.split())
        total_words = "{:,}".format(total_words)

    return render_template('session_detail.html',
                         recording_session=session_obj,
                         jobs=jobs,
                         job_durations=job_durations,
                         transcript=transcript_text,
                         user_transcripts=user_transcripts,
                         llm_stats=llm_stats,
                         user_metrics=user_metrics,
                         integrations=integrations,
                         total_duration=total_duration,
                         total_words=total_words)

@app.route('/session/<int:session_id>/save_user_transcript', methods=['POST'])
@login_required
def save_user_transcript(session_id):
    session_obj = Session.query.get_or_404(session_id)
    username = request.form.get('username')
    new_content = request.form.get('content')

    transcript = Transcript.query.filter_by(session_id=session_id, username=username).first()
    if transcript:
        transcript.content = new_content
        db.session.commit()

        try:
            user_path = os.path.join(session_obj.directory_path, "transcripts", f"{username}_transcript.txt")
            with open(user_path, 'w', encoding='utf-8') as f:
                f.write(new_content)
        except Exception as e:
            logging.error(f"Failed to save user transcript to disk: {e}")

        flash(f'Transcript for {username} updated.', 'success')
    else:
        flash('User transcript not found.', 'error')

    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/session/<int:session_id>/save_master_transcript', methods=['POST'])
@login_required
def save_master_transcript(session_id):
    session_obj = Session.query.get_or_404(session_id)
    new_content = request.form.get('content')

    session_obj.transcript_text = new_content
    db.session.commit()

    try:
        path = os.path.join(session_obj.directory_path, "session_transcript.txt")
        with open(path, 'w', encoding='utf-8') as f:
            f.write(new_content)
    except Exception as e:
        logging.error(f"Failed to save master transcript to disk: {e}")

    flash('Master transcript updated.', 'success')
    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/session/<int:session_id>/save_recap', methods=['POST'])
@login_required
def save_recap(session_id):
    session_obj = Session.query.get_or_404(session_id)
    new_content = request.form.get('content')

    session_obj.summary_text = new_content
    db.session.commit()

    try:
        path = os.path.join(session_obj.directory_path, "session_recap.txt")
        with open(path, 'w', encoding='utf-8') as f:
            f.write(new_content)
    except Exception as e:
        logging.error(f"Failed to save recap to disk: {e}")

    flash('Recap updated.', 'success')
    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/session/<int:session_id>/download/<file_type>')
@login_required
def download_file(session_id, file_type):
    session_obj = Session.query.get_or_404(session_id)

    if file_type == 'recap':
        content = session_obj.summary_text
        filename = f"Recap_{session_obj.original_filename}.md"
        mimetype = "text/markdown"
    elif file_type == 'transcript':
        content = session_obj.transcript_text
        filename = f"Transcript_{session_obj.original_filename}.txt"
        mimetype = "text/plain"
    elif file_type.startswith('user_'):
        username = file_type.split('user_', 1)[1]
        t = Transcript.query.filter_by(session_id=session_id, username=username).first()
        if t:
            content = t.content
            filename = f"{username}_{session_obj.original_filename}.txt"
            mimetype = "text/plain"
        else:
            return "User transcript not found", 404
    else:
        return "Invalid file type", 400

    return Response(
        content,
        mimetype=mimetype,
        headers={"Content-disposition": f"attachment; filename={filename}"}
    )

def _ensure_session_files(session_obj, target_user=None):
    logging.info(f"Checking files for Session {session_obj.id} (User: {target_user})...")

    if os.path.exists(session_obj.directory_path):
        flacs = [f for f in os.listdir(session_obj.directory_path) if f.endswith('.flac')]

        if target_user:
            if any(target_user in f for f in flacs):
                logging.info("Target user file found on disk.")
                return True
        elif flacs:
            logging.info("Session files found on disk.")
            return True

    archive_dir = '/data/archive'
    archive_path = os.path.join(archive_dir, session_obj.original_filename)

    if not os.path.exists(archive_path):
         for f in os.listdir(archive_dir):
            if f.endswith(session_obj.original_filename):
                archive_path = os.path.join(archive_dir, f)
                logging.info(f"Found archive match: {archive_path}")
                break

    if os.path.exists(archive_path):
        try:
            os.makedirs(session_obj.directory_path, exist_ok=True)
            with zipfile.ZipFile(archive_path, 'r') as zip_ref:
                if target_user:
                    found_in_zip = False
                    for name in zip_ref.namelist():
                        if target_user in name and name.endswith('.flac'):
                            logging.info(f"Extracting single file: {name}")
                            zip_ref.extract(name, session_obj.directory_path)
                            found_in_zip = True
                            break
                    if not found_in_zip:
                        logging.warning(f"User {target_user} not found in zip. Extracting all.")
                        zip_ref.extractall(session_obj.directory_path)
                else:
                    logging.info("Extracting full session.")
                    zip_ref.extractall(session_obj.directory_path)
            return True
        except Exception as e:
            logging.error(f"Archive restoration failed: {e}")
            flash(f"Error restoring from archive: {e}", "danger")
            return False

    logging.error(f"Archive not found for: {session_obj.original_filename}")
    return False

@app.route('/session/<int:session_id>/action/<action_type>', methods=['POST'])
@login_required
def session_action(session_id, action_type):
    session_obj = Session.query.get_or_404(session_id)

    def ensure_files_exist(target_user=None):
        return _ensure_session_files(session_obj, target_user)

    if action_type == 'retranscribe' or action_type.startswith('retranscribe_user_'):

        target_user = None
        if action_type.startswith('retranscribe_user_'):
            target_user = action_type.split('retranscribe_user_', 1)[1]

        if not ensure_files_exist(target_user):
            flash('Error: Source files not found in /data/input or /data/archive.', 'danger')
            return redirect(url_for('session_detail', session_id=session_obj.id))

        if target_user:
            step_name = f"transcribe:{target_user}"
            flash(f'Re-transcription queued for user: {target_user}', 'success')
        else:
            step_name = "transcribe"
            flash('Full session re-transcription queued.', 'success')

        new_job = Job(session_id=session_obj.id, step=step_name, status='pending', logs="Queued by user...")
        db.session.add(new_job)
        session_obj.status = "Processing"
        db.session.commit()

    elif action_type == 'rebuild_transcript':
        try:
            transcripts = Transcript.query.filter_by(session_id=session_obj.id).all()
            all_lines = []
            ts_pattern = re.compile(r'^\[(\d{2}:\d{2}:\d{2})\]')

            for t in transcripts:
                if not t.content: continue
                for line in t.content.split('\n'):
                    match = ts_pattern.match(line)
                    if match:
                        ts_str = match.group(1)
                        h, m, s = map(int, ts_str.split(':'))
                        seconds = h*3600 + m*60 + s
                        all_lines.append((seconds, line))
                    else:
                        all_lines.append((999999, line))

            all_lines.sort(key=lambda x: x[0])
            final_text = "\n".join([x[1] for x in all_lines])

            # Apply username renaming (only) so the stored master transcript uses display names
            if session_obj.campaign:
                final_text = apply_transcript_options(final_text, session_obj.campaign)

            session_obj.transcript_text = final_text
            db.session.commit()

            path = os.path.join(session_obj.directory_path, "session_transcript.txt")
            with open(path, 'w', encoding='utf-8') as f:
                f.write(final_text)

            flash('Master transcript rebuilt from user transcripts.', 'success')

        except Exception as e:
            flash(f'Rebuild failed: {str(e)}', 'danger')

    elif action_type == 'rerun_scripts':
        new_job = Job(session_id=session_obj.id, step='run_scripts', status='pending')
        new_job.logs = "Queued for manual script execution..."
        db.session.add(new_job)
        db.session.commit()
        flash('Scripts queued for execution.', 'success')

    elif action_type == 'regenerate_summary':
        transcript_path = os.path.join(session_obj.directory_path, "session_transcript.txt")
        if not os.path.exists(transcript_path) and not session_obj.transcript_text:
             flash('Error: No transcript found.', 'danger')
             return redirect(url_for('session_detail', session_id=session_obj.id))

        # Optional one-off (or sticky, until cleared) model override for this
        # session — lets you swap models on a session that's stuck erroring
        # without touching the campaign/global defaults used by every other
        # session.
        override_provider = (request.form.get('llm_provider') or '').strip()
        override_model = (request.form.get('llm_model') or '').strip()
        session_obj.session_llm_provider = override_provider or None
        session_obj.session_llm_model = override_model or None

        new_job = Job(session_id=session_obj.id, step='summarize_only', status='pending')
        new_job.logs = "Queued for Summary Re-generation"
        if override_provider or override_model:
            new_job.logs += f"\nModel override for this session: {session_obj.session_llm_provider or '(inherited provider)'} / {session_obj.session_llm_model or '(inherited model)'}"
        db.session.add(new_job)
        session_obj.status = "Processing"
        db.session.commit()
        flash('Summary re-generation queued.', 'success')

    elif action_type == 'post_discord':
        if not session_obj.summary_text:
             flash('Error: No summary available to post.', 'danger')
             return redirect(url_for('session_detail', session_id=session_obj.id))

        new_job = Job(session_id=session_obj.id, step='post_discord', status='pending')
        new_job.logs = "Queued for Discord Posting..."
        db.session.add(new_job)
        session_obj.status = "Processing"
        db.session.commit()
        flash('Discord post queued.', 'success')

    return redirect(url_for('session_detail', session_id=session_obj.id))

@app.route('/session/<int:session_id>/run_actions', methods=['POST'])
@login_required
def run_session_actions(session_id):
    """Queue the actions ticked in the Session Actions checklist, in a fixed, safe order."""
    session_obj = Session.query.get_or_404(session_id)

    step_for_action = {
        'retranscribe': 'transcribe',
        'rebuild_transcript': 'rebuild_transcript',
        'regenerate_summary': 'summarize_only',
        'rerun_scripts': 'run_scripts',
        'post_discord': 'post_discord',
        'cleanup_files': 'cleanup_files',
    }
    # Run order matters: transcript -> master -> recap -> scripts -> Discord -> cleanup
    order = ['retranscribe', 'rebuild_transcript', 'regenerate_summary',
             'rerun_scripts', 'post_discord', 'cleanup_files']
    # A full re-transcription already rebuilds the master transcript and then
    # queues a recap, post-recap scripts and (if enabled) the Discord post.
    covered_by_retranscribe = {'rebuild_transcript', 'regenerate_summary', 'rerun_scripts', 'post_discord'}

    selected = set(request.form.getlist('actions')) & set(step_for_action)
    if not selected:
        flash('No actions selected.', 'info')
        return redirect(url_for('session_detail', session_id=session_id))

    # Optional model override for the recap (only present in the form when the
    # fields were enabled). Blank clears the override; absent leaves it alone.
    override_note = ""
    if ('llm_provider' in request.form or 'llm_model' in request.form) \
            and (selected & {'retranscribe', 'regenerate_summary'}):
        override_provider = (request.form.get('llm_provider') or '').strip()
        override_model = (request.form.get('llm_model') or '').strip()
        session_obj.session_llm_provider = override_provider or None
        session_obj.session_llm_model = override_model or None
        if override_provider or override_model:
            override_note = (f"\nModel override for this session: "
                             f"{session_obj.session_llm_provider or '(inherited provider)'} / "
                             f"{session_obj.session_llm_model or '(inherited model)'}")

    if 'retranscribe' in selected:
        if not _ensure_session_files(session_obj):
            flash('Re-transcribe skipped: source files not found in /data/input or /data/archive.', 'danger')
            selected.discard('retranscribe')
        else:
            folded = selected & covered_by_retranscribe
            if folded:
                selected -= covered_by_retranscribe
                flash('Re-transcribe already rebuilds the master transcript and then re-runs the recap, '
                      'post-recap scripts and Discord post (if enabled for the campaign), so those '
                      'selections were folded into it.', 'info')

    if 'rebuild_transcript' in selected and not Transcript.query.filter_by(session_id=session_obj.id).count():
        flash('Master transcript rebuild skipped: no per-user transcripts exist.', 'danger')
        selected.discard('rebuild_transcript')

    if 'regenerate_summary' in selected:
        has_transcript = bool(session_obj.transcript_text) or os.path.exists(
            os.path.join(session_obj.directory_path, "session_transcript.txt"))
        if not has_transcript and 'rebuild_transcript' not in selected:
            flash('Re-request recap skipped: no transcript found.', 'danger')
            selected.discard('regenerate_summary')

    if 'post_discord' in selected and not session_obj.summary_text and 'regenerate_summary' not in selected:
        flash('Post to Discord skipped: no recap available to post.', 'danger')
        selected.discard('post_discord')

    queued_labels = []
    for action in order:
        if action not in selected:
            continue
        job = Job(session_id=session_obj.id, step=step_for_action[action], status='pending',
                  logs=f"{CHECKLIST_MARKER}...")
        if action == 'regenerate_summary':
            job.logs += override_note
        db.session.add(job)
        db.session.flush()  # assigns ids in order, which is the order the worker runs them
        queued_labels.append(action.replace('_', ' '))

    if queued_labels:
        session_obj.status = "Processing"
        db.session.commit()
        flash(f"Queued {len(queued_labels)} action(s): {', '.join(queued_labels)}.", 'success')
    else:
        db.session.commit()

    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/session/<int:session_id>/status')
@login_required
def session_status_api(session_id):
    session_obj = Session.query.get_or_404(session_id)
    jobs = Job.query.filter_by(session_id=session_obj.id).order_by(Job.created_at.asc()).all()

    transcript_text = session_obj.transcript_text or ""

    user_transcripts = {}
    for t in session_obj.transcripts:
        user_transcripts[t.username] = t.content

    jobs_data = []
    for job in jobs:
        jobs_data.append({
            'id': job.id,
            'step': job.step,
            'status': job.status,
            'logs': job.logs,
            'updated_at': job.updated_at.strftime('%H:%M:%S')
        })

    return jsonify({
        'session_status': session_obj.status,
        'transcript': transcript_text,
        'transcript_ready': bool(transcript_text),
        'summary': session_obj.summary_text,
        'user_transcripts': user_transcripts,
        'jobs': jobs_data
    })

@app.route('/session/<int:session_id>/cleanup_files', methods=['POST'])
@login_required
def cleanup_session_files(session_id):
    session_obj = Session.query.get_or_404(session_id)
    removed = []
    errors = []

    REMOVABLE_EXTENSIONS = {'.flac', '.zip', '.opus', '.ogg', '.mp3', '.wav', '.m4a'}

    if os.path.exists(session_obj.directory_path):
        for fname in os.listdir(session_obj.directory_path):
            if any(fname.lower().endswith(ext) for ext in REMOVABLE_EXTENSIONS):
                fpath = os.path.join(session_obj.directory_path, fname)
                try:
                    os.remove(fpath)
                    removed.append(fname)
                except Exception as e:
                    errors.append(f"{fname}: {e}")

    if removed:
        flash(f'Removed {len(removed)} file(s): {", ".join(removed)}', 'success')
    else:
        flash('No raw audio files found to remove.', 'info')
    if errors:
        flash(f'Could not remove: {"; ".join(errors)}', 'warning')

    return redirect(url_for('session_detail', session_id=session_id))

@app.route('/session/<int:session_id>/delete', methods=['POST'])
@login_required
def delete_session(session_id):
    session_obj = Session.query.get_or_404(session_id)
    campaign_id = session_obj.campaign_id

    try:
        if os.path.exists(session_obj.directory_path):
            shutil.rmtree(session_obj.directory_path)
    except Exception as e:
        logging.error(f"Error deleting directory for session {session_id}: {e}")

    try:
        db.session.delete(session_obj)
        db.session.commit()
        renumber_campaign_sessions(campaign_id)
        flash(f'Session "{session_obj.original_filename}" deleted.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error deleting session from DB: {e}', 'error')

    return redirect(url_for('dashboard'))

if not os.environ.get("SCRIBBLE_MIGRATE_ONLY") and \
   (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true"):
    job_manager = JobManager(app)
    job_manager.start()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=13131, debug=True)
