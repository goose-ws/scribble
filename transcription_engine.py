import os
import glob
import logging
import threading
import time
from datetime import datetime
from faster_whisper import WhisperModel
from database import db
from models import Session, Job, Transcript
from config import get_effective_config
from sqlalchemy import text


class TranscriptionFailedError(Exception):
    """Raised when none of the audio files could be transcribed.

    The message is written to be read as-is in the job log, so the worker
    shows it without a traceback (see `user_facing`).
    """
    user_facing = True


# --- Custom Log Handler ---
class DBLogHandler(logging.Handler):
    FLUSH_EVERY = 1 # write to DB once per log line

    def __init__(self, job_id, app):
        super().__init__()
        self.job_id = job_id
        self.app = app
        self._buffer = []

    def emit(self, record):
        timestamp = datetime.now().strftime('%H:%M:%S')
        self._buffer.append(f"\n[{timestamp}] {self.format(record)}")
        if len(self._buffer) >= self.FLUSH_EVERY:
            self.flush()

    def flush(self):
        if not self._buffer:
            return
        pending = "".join(self._buffer)
        self._buffer.clear()
        with self.app.app_context():
            try:
                job = Job.query.get(self.job_id)
                if job:
                    job.logs += pending
                    db.session.commit()
            except Exception:
                pass

# Helper to format seconds
def format_timestamp(seconds):
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return "{:02d}:{:02d}:{:02d}".format(int(h), int(m), int(s))

def run_transcription(job, config, app):
    t_start = time.monotonic()   # total transcription time includes model load
    session = Session.query.get(job.session_id)
    if not session:
        raise Exception("Session not found")

    # Resolve effective config: campaign overrides take precedence over globals
    effective = get_effective_config(config, session.campaign)

    # A per-session Whisper model beats the campaign and global settings
    if session.session_whisper_model:
        effective['whisper_model'] = session.session_whisper_model
        job.logs += f"\n[Config] Using session-level Whisper model: {session.session_whisper_model}"

    # 1. Setup Logging
    db_handler = DBLogHandler(job.id, app)
    db_handler.setLevel(logging.INFO)
    fw_logger = logging.getLogger("faster_whisper")
    fw_logger.addHandler(db_handler)
    fw_logger.setLevel(logging.INFO)

    job.logs += f"\nStarting transcription for: {session.original_filename}"
    db.session.commit()

    target_user = getattr(job, 'target_user', None)

    # 2. Configure Environment
    hf_token = config.get('hf_token')  # hf_token is global-only, never overridden per campaign
    if hf_token:
        os.environ["HF_TOKEN"] = hf_token

    # 3. Initialize Whisper (uses effective config)
    device = effective.get('device', 'cuda')
    compute_type = effective.get('whisper_compute_type', 'int8')
    model_size = effective.get('whisper_model', 'small')

    # Log if campaign is overriding any whisper settings
    campaign = session.campaign
    if campaign and any(
        getattr(campaign, f, None) is not None
        for f in ('whisper_model', 'whisper_compute_type', 'whisper_language',
                  'whisper_beam_size', 'vad_onset', 'vad_offset', 'vad_method')
    ):
        job.logs += f"\n[Config] Using campaign-level overrides for transcription settings."

    try:
        model = WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=effective.get('whisper_threads') or 0,
        )
    except Exception as e:
        job.logs += f"\nFATAL: Failed to load model. {str(e)}"
        db.session.commit()
        raise e

    # 4. Find FLAC files
    flac_files = glob.glob(os.path.join(session.directory_path, "*.flac"))
    if not flac_files:
        raise Exception("No .flac files found.")

    job.logs += f"\nFound {len(flac_files)} files to transcribe."
    db.session.commit()

    master_transcript = []
    max_audio_seconds = 0.0   # each file is one speaker's full-length track, so session length = longest file
    attempted = 0
    failures = []   # (filename, error message) for files that raised

    # 5. Process each file
    for i, file_path in enumerate(flac_files):
        filename = os.path.basename(file_path)
        try:
            username = filename.split('-', 1)[1].rsplit('.', 1)[0]
        except Exception:
            username = "Unknown"

        if target_user and username != target_user:
            continue

        timestamp = datetime.now().strftime('%H:%M:%S')
        job.logs += f"\n[{timestamp}] Transcribing: {filename} (User: {username})"
        db.session.commit()

        attempted += 1
        user_transcript_lines = []

        try:
            segments, info = model.transcribe(
                file_path,
                beam_size=effective.get('whisper_beam_size', 5),
                language=effective.get('whisper_language', 'en'),
                initial_prompt=effective.get('whisper_initial_prompt') or None,
                vad_filter=True,
                vad_parameters=dict(
                    min_silence_duration_ms=500,
                    threshold=effective.get('vad_onset', 0.5),
                    min_speech_duration_ms=effective.get('vad_offset', 0.363)
                )
            )

            max_audio_seconds = max(max_audio_seconds, getattr(info, 'duration', 0) or 0)

            for segment in segments:
                start_fmt = format_timestamp(segment.start)
                text = segment.text.strip()
                if text:
                    line = f"[{start_fmt}] {username}: {text}"
                    master_transcript.append((segment.start, line))
                    user_transcript_lines.append(line)

            user_full_text = "\n".join(user_transcript_lines)

            # Save to Disk
            transcript_dir = os.path.join(session.directory_path, "transcripts")
            os.makedirs(transcript_dir, exist_ok=True)
            user_file_path = os.path.join(transcript_dir, f"{username}_transcript.txt")
            with open(user_file_path, 'w', encoding='utf-8') as f:
                f.write(user_full_text)

            # Save to DB
            existing_transcript = Transcript.query.filter_by(
                session_id=session.id, username=username
            ).first()
            if existing_transcript:
                existing_transcript.content = user_full_text
            else:
                new_transcript = Transcript(
                    session_id=session.id,
                    username=username,
                    filename=filename,
                    content=user_full_text
                )
                db.session.add(new_transcript)

            timestamp = datetime.now().strftime('%H:%M:%S')
            job.logs += f"\n[{timestamp}] - Completed {filename}: {len(user_transcript_lines)} lines saved."
            db.session.commit()

        except Exception as e:
            job.logs += f"\nERROR processing file {filename}: {e}"
            failures.append((filename, str(e)))
            db.session.commit()
            continue

    # If every file failed, stop here rather than saving an empty transcript.
    # Raising skips archiving, source cleanup and the summary job (the worker only
    # does those after this function returns), and leaves any existing transcript intact.
    if attempted and len(failures) == attempted:
        db_handler.flush()
        fw_logger.removeHandler(db_handler)
        first_file, first_error = failures[0]
        raise TranscriptionFailedError(
            f"None of the {attempted} audio file(s) could be transcribed, so no transcript was saved "
            f"(any existing transcript was left unchanged). Nothing was archived, deleted or summarized; "
            f"fix the cause and retry. First error, for {first_file}: {first_error}"
        )

    # 6. Cleanup & Save Master
    db_handler.flush()
    fw_logger.removeHandler(db_handler)
    master_transcript.sort(key=lambda x: x[0])
    final_text = "\n".join([x[1] for x in master_transcript])
    
    # Apply campaign options (username substitution, timestamp removal, line consolidation)
    from app import apply_transcript_options
    final_text = apply_transcript_options(final_text, session.campaign)

    transcript_path = os.path.join(session.directory_path, "session_transcript.txt")
    with open(transcript_path, 'w', encoding='utf-8') as f:
        f.write(final_text)

    job.logs += f"\nMaster transcript saved to: {transcript_path}"
    session.transcript_text = final_text

    # Record what was used for the Discord recap (full runs only)
    if not target_user:
        session.whisper_model_used = model_size
        session.audio_duration_seconds = max_audio_seconds or None
        session.transcription_seconds = time.monotonic() - t_start
    db.session.commit()

    return True