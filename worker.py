import time
import threading
import logging
import traceback
import shutil
import os
import re
import subprocess
import requests
from datetime import datetime
from database import db
from models import Job, Session
from config import load_config

# Configure Logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def get_archive_path(campaign_name, session_date):
    """Generate a unique archive path: '[Campaign] - YYYY-MM-DD.zip', with -2/-3 suffix on collision."""
    import pytz
    archive_dir = '/data/archive'
    safe_name = re.sub(r'[^\w\s\-]', '', campaign_name).strip()

    if session_date:
        target_tz_str = os.environ.get('TZ', 'UTC')
        try:
            local_tz = pytz.timezone(target_tz_str)
            utc_dt = session_date.replace(tzinfo=pytz.utc)
            date_str = utc_dt.astimezone(local_tz).strftime('%Y-%m-%d')
        except Exception:
            date_str = session_date.strftime('%Y-%m-%d')
    else:
        date_str = datetime.now().strftime('%Y-%m-%d')

    base = f"{safe_name} - {date_str}"
    candidate = os.path.join(archive_dir, f"{base}.zip")
    if not os.path.exists(candidate):
        return candidate

    counter = 2
    while True:
        candidate = os.path.join(archive_dir, f"{base}-{counter}.zip")
        if not os.path.exists(candidate):
            return candidate
        counter += 1

# Jobs queued from the session "Actions" checklist start their log with this
# marker. If one of them fails, the remaining checklist jobs for the same
# session are skipped (so e.g. a failed recap does not go on to post the old
# recap to Discord, or delete audio you still need to retry with).
CHECKLIST_MARKER = "Queued from action checklist"


class JobManager(threading.Thread):
    def __init__(self, app):
        super().__init__()
        self.app = app
        self.daemon = True
        self.running = True

    def reset_stuck_jobs(self):
        """Resets any jobs stuck in 'processing' state back to 'pending' on startup."""
        with self.app.app_context():
            stuck_jobs = Job.query.filter_by(status='processing').all()
            if stuck_jobs:
                logging.warning(f"Found {len(stuck_jobs)} stuck jobs. Resetting to pending...")
                for job in stuck_jobs:
                    job.status = 'pending'
                    job.logs += "\n\n[System Restart] Job was interrupted. Resetting to pending..."
                db.session.commit()

    def run(self):
        logging.info("Job Manager Started...")

        # Run Reset Logic Once on Boot
        self.reset_stuck_jobs()

        while self.running:
            try:
                with self.app.app_context():
                    # Get the oldest pending job
                    job = Job.query.filter_by(status='pending').order_by(Job.created_at.asc(), Job.id.asc()).first()
                    if job:
                        # Mark as processing immediately
                        job.status = 'processing'
                        db.session.commit()
                        self.process_job(job)
                    else:
                        time.sleep(2)
            except Exception as e:
                logging.error(f"Worker Loop Error: {e}")
                time.sleep(5)

    def run_campaign_scripts(self, job, config):
        """
        Helper to run bash scripts attached to a campaign.
        Arguments passed to script: $1 = recap_path, $2 = transcript_path
        """
        session = job.session
        script_dir = "/data/scripts"

        # Use script_paths (String) instead of scripts (Relationship)
        if not session.campaign or not session.campaign.script_paths:
            return

        # Parse the comma-separated string
        script_names = [s.strip() for s in session.campaign.script_paths.split(',') if s.strip()]

        if not script_names:
            return

        # --- 1. PREPARE TEMP FILES ---
        job.logs += "\n[System] Staging temporary files for scripts..."

        # [FIX] Ensure the directory exists before writing to it
        os.makedirs(session.directory_path, exist_ok=True)

        transcript_path = os.path.join(session.directory_path, "session_transcript.txt")
        recap_path = os.path.join(session.directory_path, "session_recap.txt")
        files_to_cleanup = []

        try:
            # Stage Transcript
            if session.transcript_text:
                with open(transcript_path, 'w', encoding='utf-8') as f:
                    f.write(session.transcript_text)
                files_to_cleanup.append(transcript_path)

            # Stage Recap
            if session.summary_text:
                with open(recap_path, 'w', encoding='utf-8') as f:
                    f.write(session.summary_text)
                files_to_cleanup.append(recap_path)
        except Exception as e:
            job.logs += f"\n[Error] Failed to stage files: {e}"
            return

        job.logs += f"\n--- Executing {len(script_names)} Campaign Scripts ---"

        # --- 2. RUN SCRIPTS ---
        for script_name in script_names:
            script_name = os.path.basename(script_name)
            script_full_path = os.path.join(script_dir, script_name)

            if os.path.exists(script_full_path):
                # Ensure executable
                try:
                    os.chmod(script_full_path, 0o755)
                except Exception as e:
                    job.logs += f"\nWarning: Could not chmod script: {e}"

                job.logs += f"\nRunning: {script_name}"
                db.session.commit()

                try:
                    # Pass recap path as $1, transcript path as $2
                    result = subprocess.run(
                        [script_full_path, recap_path, transcript_path],
                        capture_output=True,
                        text=True,
                        timeout=300
                    )

                    if result.stdout:
                        job.logs += f"\n[STDOUT]: {result.stdout}"
                    if result.stderr:
                        job.logs += f"\n[STDERR]: {result.stderr}"

                    if result.returncode == 0:
                        job.logs += f"\nFinished: {script_name} (Success)"
                    else:
                        job.logs += f"\nFailed: {script_name} (Exit Code {result.returncode})"

                except Exception as e:
                    job.logs += f"\nScript execution error: {str(e)}"
            else:
                job.logs += f"\nSkipping: {script_name} (File not found at {script_full_path})"

            db.session.commit()

        # --- 3. CLEANUP TEXT FILES ---
        job.logs += "\n[Cleanup] Removing temporary script inputs..."
        for f_path in files_to_cleanup:
            try:
                if os.path.exists(f_path):
                    os.remove(f_path)
            except Exception as e:
                job.logs += f"\n[Warning] Failed to delete {os.path.basename(f_path)}: {e}"

    def settle_session_status(self, session):
        """After a standalone step, restore a sensible session status once nothing else is queued."""
        remaining = Job.query.filter(
            Job.session_id == session.id,
            Job.status.in_(['pending', 'processing']),
            Job.id != getattr(self, '_current_job_id', None)
        ).count()
        if remaining == 0:
            session.status = "Completed" if session.summary_text else "Ready"

    def rebuild_master_transcript(self, job, session):
        """Merge the per-user transcripts into the session's master transcript."""
        from app import apply_transcript_options
        from models import Transcript

        transcripts = Transcript.query.filter_by(session_id=session.id).all()
        if not any(t.content for t in transcripts):
            err = Exception("No per-user transcripts found to rebuild the master transcript from.")
            err.user_facing = True
            raise err

        all_lines = []
        ts_pattern = re.compile(r'^\[(\d{2}:\d{2}:\d{2})\]')
        for t in transcripts:
            if not t.content:
                continue
            for line in t.content.split('\n'):
                match = ts_pattern.match(line)
                if match:
                    h, m, sec = map(int, match.group(1).split(':'))
                    all_lines.append((h * 3600 + m * 60 + sec, line))
                else:
                    all_lines.append((999999, line))

        all_lines.sort(key=lambda x: x[0])
        final_text = "\n".join(x[1] for x in all_lines)

        # Apply username renaming so the stored master transcript uses display names
        if session.campaign:
            final_text = apply_transcript_options(final_text, session.campaign)

        session.transcript_text = final_text
        os.makedirs(session.directory_path, exist_ok=True)
        with open(os.path.join(session.directory_path, "session_transcript.txt"), 'w', encoding='utf-8') as f:
            f.write(final_text)

        job.logs += f"\nMaster transcript rebuilt from {len(transcripts)} user transcript(s)."

    def cleanup_session_files(self, job, session):
        """Delete raw audio files for a session from disk (record, transcript and recap are kept)."""
        removable = {'.flac', '.zip', '.opus', '.ogg', '.mp3', '.wav', '.m4a'}
        removed, errors = [], []
        if os.path.exists(session.directory_path):
            for fname in os.listdir(session.directory_path):
                if any(fname.lower().endswith(ext) for ext in removable):
                    try:
                        os.remove(os.path.join(session.directory_path, fname))
                        removed.append(fname)
                    except Exception as e:
                        errors.append(f"{fname}: {e}")
        if removed:
            job.logs += f"\nRemoved {len(removed)} file(s): {', '.join(removed)}"
        else:
            job.logs += "\nNo raw audio files found to remove."
        if errors:
            job.logs += f"\nCould not remove: {'; '.join(errors)}"

    def process_job(self, job):
        """
        Executes the specific task based on job.step
        NOTE: This runs inside the 'with self.app.app_context():' block from run()
        """
        logging.info(f"Processing Job {job.id}: {job.step} for Session {job.session_id}")
        self._current_job_id = job.id

        try:
            config = load_config()
            session = job.session # Access directly from job object (already attached)

            target_user = None

            # --- 1. TRANSCRIPTION ---
            if job.step == 'transcribe' or job.step.startswith('transcribe:'):
                from transcription_engine import run_transcription
                if job.step.startswith('transcribe:'):
                    target_user = job.step.split('transcribe:', 1)[1]
                    job.logs += f"\nTarget User: {target_user}"

                # Run Transcription
                run_transcription(job, config, self.app)

                # ✅ FIX: Commit the completed status NOW, before any cleanup or
                # follow-up work. This prevents the job from getting stuck in
                # 'processing' if a crash/restart happens during cleanup below.
                job.status = 'completed'
                db.session.commit()

                # Archive the zip and clean up flacs
                archive_dir = '/data/archive'
                zip_src = os.path.join(session.directory_path, session.original_filename)
                archive_exists = False

                # Check if already archived (handles crash/retry case)
                for f in os.listdir(archive_dir):
                    if f == session.original_filename or f.endswith(session.original_filename):
                        archive_exists = True
                        break

                # Move zip to archive with friendly name if enabled
                if not archive_exists and config.get('archive_zip') and os.path.exists(zip_src):
                    archive_path = get_archive_path(session.campaign.name, session.session_date)
                    archive_name = os.path.basename(archive_path)
                    try:
                        shutil.move(zip_src, archive_path)
                        session.original_filename = archive_name
                        db.session.commit()
                        archive_exists = True
                        job.logs += f"\n[Archive] Saved as: {archive_name}"
                    except Exception as e:
                        job.logs += f"\n[Archive Warning] Could not archive zip: {e}"

                # Remove flac files now that the archive is confirmed
                if archive_exists:
                    job.logs += "\n[Cleanup] Removing source audio files..."
                    try:
                        for f in os.listdir(session.directory_path):
                            if f.endswith('.flac'):
                                os.remove(os.path.join(session.directory_path, f))
                    except Exception as e:
                        job.logs += f"\n[Cleanup Warning] {e}"

                # Trigger Summarize ONLY if it was a FULL transcription
                if not target_user:
                    new_job = Job(session_id=session.id, step='summarize', status='pending')
                    new_job.logs = "Queued automatically after transcription."
                    db.session.add(new_job)
                    session.status = "Analyzing"
                else:
                    session.status = "Ready"

                db.session.commit()  # Second commit: queue summarize + update session status
                return

            # --- 2. SUMMARIZATION (Auto & Manual) ---
            elif job.step in ['summarize', 'summarize_only']:
                from llm_engine import run_summary

                should_post = (job.step == 'summarize')

                # Run LLM (Generates DB content)
                run_summary(job, config, post_to_discord_enabled=should_post)

                # Run Scripts (Only for full summarize)
                if job.step == 'summarize':
                    self.run_campaign_scripts(job, config)
                else:
                    job.logs += "\nScript execution skipped (Recap Generation Only)."

                session.status = "Completed"
                job.status = 'completed'
                db.session.commit()
                return

            # --- 3. MANUAL SCRIPT RUN ---
            elif job.step == 'run_scripts':
                self.run_campaign_scripts(job, config)
                job.status = 'completed'
                self.settle_session_status(session)
                db.session.commit()
                return

            # --- 3b. MASTER TRANSCRIPT REBUILD ---
            elif job.step == 'rebuild_transcript':
                self.rebuild_master_transcript(job, session)
                job.status = 'completed'
                self.settle_session_status(session)
                db.session.commit()
                return

            # --- 3c. RAW FILE CLEANUP ---
            elif job.step == 'cleanup_files':
                self.cleanup_session_files(job, session)
                job.status = 'completed'
                self.settle_session_status(session)
                db.session.commit()
                return

            # --- 4. DISCORD POSTING ---
            elif job.step == 'post_discord':
                from llm_engine import run_discord_post
                run_discord_post(job, config)
                session.status = 'Completed'
                job.status = 'completed'
                db.session.commit()
                return

        except Exception as e:
            # Always keep the full traceback in the server logs regardless of
            # error type, so real bugs stay debuggable.
            logging.error(f"Job Failed: {e}")
            logging.error(traceback.format_exc())

            job.status = 'error'

            from llm_engine import SummaryGenerationError
            if isinstance(e, SummaryGenerationError) or getattr(e, 'user_facing', False):
                # Expected, already-diagnosed failure (e.g. provider outage
                # after exhausting retries, or no audio file transcribing) — the message is written to be
                # read as-is, so skip the traceback noise in the job log.
                job.logs += f"\nJob failed: {str(e)}"
            else:
                job.logs += f"\nCRITICAL ERROR: {str(e)}\n{traceback.format_exc()}"

            if 'session' in locals() and session:
                session.status = "Error"

            # If this job came from the action checklist, skip the rest of that
            # checklist run for this session.
            if CHECKLIST_MARKER in (job.logs or ''):
                later = Job.query.filter(
                    Job.session_id == job.session_id,
                    Job.status == 'pending',
                    Job.id > job.id
                ).all()
                for j in later:
                    if CHECKLIST_MARKER in (j.logs or ''):
                        j.status = 'error'
                        j.logs += "\nSkipped: an earlier selected step failed."
            db.session.commit()