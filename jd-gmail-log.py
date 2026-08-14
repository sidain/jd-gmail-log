import os.path
import base64
import csv
import glob
import json
import logging
import random
import re
import requests
import shutil

import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = [
    'https://www.googleapis.com/auth/gmail.modify',
    'https://www.googleapis.com/auth/spreadsheets'
]

# CONFIGURATION
APPLIED_LABEL = '_ _ JOB SEARCH/a APPLIED'
DECLINED_LABEL = '_ _ JOB SEARCH/a DECLINED'
PROCESSED_LABEL = '_ _ JOB SEARCH/IC'

SPREADSHEET_ID = '1EUFfZjv1Pb_3hueE15fJ7Eccze79gM4hOcK-0lQ0umk'
# Extended to Column J for Gmail Link
RANGE_NAME = 'Applied!A:J'      # Columns: Date, Title, Company, Email, URL, Status, Source, MessageID, Notes, Gmail Link
TOKEN_PATH = 'secrets/token.json'

# --- Local CSV Backup Config ---
LOG_DIR = 'logs'
ARCHIVE_DIR = os.path.join(LOG_DIR, 'archives')
RUN_TIMESTAMP = datetime.now().strftime('%Y%m%d_%H%M%S')
CSV_PATH = os.path.join(LOG_DIR, f'processed_applications_{RUN_TIMESTAMP}.csv')

# --- Local LLM (Ollama) config ---
OLLAMA_URL = 'http://localhost:11434/api/generate'
OLLAMA_MODEL = 'qwen2.5:7b-instruct'
OLLAMA_TIMEOUT = 30

EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "company": {"type": "string"},
        "source": {"type": "string"},
        "category": {
            "type": "string",
            "enum": [
                "application_confirmation", "recruiter_followup", "cold_outreach",
                "rejection", "interview_request", "status_update", "other"
            ]
        },
        "notes": {"type": "string"}
    },
    "required": ["title", "company", "source", "category", "notes"]
}


def setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f'jd_gmail_log_{RUN_TIMESTAMP}.log')

    logger = logging.getLogger('jd_gmail_log')
    logger.setLevel(logging.DEBUG)

    file_handler = logging.FileHandler(log_path, encoding='utf-8')
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s'))

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter('%(message)s'))

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)

    logger.info(f"Log file for this run: {log_path}")
    return logger


def archive_old_files(logger):
    """Moves all but the most recently modified CSV and log file directly under
    LOG_DIR into LOG_DIR/archives, leaving this run's files (the newest of each
    type) in place."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    patterns = {
        'CSV': os.path.join(LOG_DIR, 'processed_applications_*.csv'),
        'log': os.path.join(LOG_DIR, 'jd_gmail_log_*.log'),
    }
    for label, pattern in patterns.items():
        files = [f for f in glob.glob(pattern) if os.path.isfile(f)]
        if len(files) <= 1:
            continue
        files.sort(key=os.path.getmtime, reverse=True)
        newest, older = files[0], files[1:]
        moved = 0
        for f in older:
            dest = os.path.join(ARCHIVE_DIR, os.path.basename(f))
            try:
                shutil.move(f, dest)
                moved += 1
            except Exception as e:
                logger.error(f"Failed to archive {label} file {f}: {e}")
        if moved:
            logger.info(f"Archived {moved} old {label} file(s) to {ARCHIVE_DIR}; kept most recent: {newest}")


def append_to_csv(row_data, logger):
    """Appends a processed job record to a local CSV backup file."""
    os.makedirs(LOG_DIR, exist_ok=True)
    file_exists = os.path.exists(CSV_PATH)
    
    headers = ["Date", "Title", "Company", "Email", "URL", "Status", "Source", "MessageID", "Notes", "Gmail Link"]
    
    try:
        with open(CSV_PATH, mode='a', newline='', encoding='utf-8') as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow(headers)
            writer.writerow(row_data)
        logger.debug(f"Successfully appended entry to local CSV backup: {CSV_PATH}")
    except Exception as e:
        logger.error(f"Failed to write to local CSV backup ({CSV_PATH}): {e}")


def parse_email_date(date_str):
    """Normalizes raw MIME email date string into YYYY-MM-DD."""
    try:
        dt = parsedate_to_datetime(date_str)
        return dt.strftime('%Y-%m-%d')
    except Exception:
        return date_str


def build_gmail_link(msg_id):
    """Constructs a direct 1-click URL to view the message in Gmail web interface."""
    return f"https://mail.google.com/mail/u/0/#all/{msg_id}"


def get_valid_creds():
    """Loads cached creds, refreshing or re-running the consent flow as needed.
    Self-heals on invalid_grant by discarding the stale token and re-authenticating."""
    creds = None
    if os.path.exists(TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                logging.getLogger('jd_gmail_log').warning(
                    f"Token refresh failed ({e}); discarding stale token and re-authenticating."
                )
                creds = None
        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_secrets_file('secrets/credentials.json', SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_PATH, 'w') as token:
            token.write(creds.to_json())
    return creds


def get_gmail_service():
    return build('gmail', 'v1', credentials=get_valid_creds())


def get_sheets_service():
    return build('sheets', 'v4', credentials=get_valid_creds())


def extract_email_body(payload):
    body = ""
    if 'body' in payload and payload['body'].get('data'):
        data = payload['body']['data']
        try:
            body = base64.urlsafe_b64decode(data.encode('ASCII')).decode('utf-8', errors='ignore')
        except Exception:
            pass

    if body:
        return body

    if 'parts' in payload:
        for part in payload['parts']:
            if part.get('mimeType', '') == 'text/plain':
                data = part['body'].get('data')
                if data:
                    try:
                        return base64.urlsafe_b64decode(data.encode('ASCII')).decode('utf-8', errors='ignore')
                    except Exception:
                        pass
            elif 'parts' in part:
                sub_body = extract_email_body(part)
                if sub_body:
                    return sub_body

    if 'parts' in payload:
        for part in payload['parts']:
            if part.get('mimeType', '') == 'text/html':
                data = part['body'].get('data')
                if data:
                    try:
                        return base64.urlsafe_b64decode(data.encode('ASCII')).decode('utf-8', errors='ignore')
                    except Exception:
                        pass

    return ""


def guess_source_from_domain(from_email):
    match = re.search(r'@([\w.-]+)', from_email)
    if not match:
        return "Unknown"
    domain = match.group(1).lower()
    domain = re.sub(r'^(mail|email|notifications?|no-?reply|alerts?|us|jobs|careers)\.', '', domain)
    core = domain.split('.')[0] if domain else domain
    core = re.sub(r'-?(mail|notifications?|alerts?)$', '', core)
    return core.replace('-', ' ').replace('_', ' ').title() if core else "Unknown"


def regex_fallback_extract(subject, body, from_email):
    company = "Needs Review"
    title = subject if subject else "Unknown Title"
    source = guess_source_from_domain(from_email)

    match_company = re.search(r'(?:applying to|to|sent to)\s+([A-Z0-9a-z\s\.\,\&]+?)(?:!|\.|\n|$)', subject, re.IGNORECASE)
    if match_company:
        comp_candidate = match_company.group(1).strip()
        company = re.sub(r'[\!\.\,\?]+$', '', comp_candidate).strip()

    return title, company, source, "LLM unavailable - used regex fallback, verify manually"


def build_llm_prompt(subject, body, from_email):
    body_snippet = body[:2500]
    return f"""You are helping extract structured metadata from a job-search email.

FROM: {from_email}
SUBJECT: {subject}
BODY:
{body_snippet}

RULES FOR EXTRACTION:
1. "title": The specific job position/role. Look in the subject line (e.g., "Indeed Application: [Title]", "application was sent to...") or body snippet. If missing, use "Unknown Title".
2. "company": The REAL hiring company name receiving the application. 
   - Parse common patterns in Subject/Body: "applying to [Company]", "application was sent to [Company]", "Application to [Company]", "joining [Company]", "@ [Company]".
   - DO NOT output "Needs Review" if the company name appears in the Subject or Body!
   - Do NOT use "LinkedIn", "Indeed", "Greenhouse", "Workday", "ZipRecruiter", "Ashby", or "Ladders" as the company name unless they are the actual employer hiring. If missing, use "Needs Review".
3. "source": ATS or Job Board Platform (e.g., Greenhouse, Lever, Workday, Ashby, LinkedIn, Indeed, ZipRecruiter, Breezy HR, SmartRecruiters, Direct).
4. "category": One of "application_confirmation", "recruiter_followup", "cold_outreach", "rejection", "interview_request", "status_update", "other".
5. "notes": DEFAULT TO AN EMPTY STRING "". Only write something here if this email is a reply/follow-up/reference to a job already applied to, but you cannot determine which application it is about from this email alone (<15 words).

Respond with ONLY a raw JSON object matching the schema."""


def extract_metadata_with_llm(subject, body, from_email, logger):
    prompt = build_llm_prompt(subject, body, from_email)
    try:
        resp = requests.post(
            OLLAMA_URL,
            json={
                "model": OLLAMA_MODEL,
                "prompt": prompt,
                "stream": False,
                "format": EXTRACTION_SCHEMA
            },
            timeout=OLLAMA_TIMEOUT
        )
        resp.raise_for_status()
        raw_text = resp.json().get('response', '').strip()

        cleaned = re.sub(r'^```(?:json)?|```$', '', raw_text, flags=re.MULTILINE).strip()
        parsed = json.loads(cleaned)

        title = parsed.get('title') or "Unknown Title"
        company = parsed.get('company') or "Needs Review"
        source = parsed.get('source') or "Unknown"
        notes = parsed.get('notes') or ""

        return title, company, source, notes

    except Exception as e:
        logger.warning(f"LLM extraction failed ({e}); falling back to regex heuristic.")
        return regex_fallback_extract(subject, body, from_email)


def execute_with_backoff(request, logger, max_retries=5, what=""):
    for attempt in range(max_retries):
        try:
            return request.execute()
        except HttpError as e:
            status = getattr(e, 'status_code', None) or getattr(e.resp, 'status', None)
            retryable = status in (403, 429, 500, 503)
            if not retryable or attempt == max_retries - 1:
                raise
            wait = (2 ** attempt) + random.uniform(0, 1)
            logger.warning(f"{what or 'API call'} hit a retryable error (status {status}), backing off {wait:.1f}s")
            time.sleep(wait)


def list_all_messages(gmail_service, query, logger):
    all_messages = []
    page_token = None
    while True:
        request = gmail_service.users().messages().list(
            userId='me', q=query, maxResults=500, pageToken=page_token
        )
        resp = execute_with_backoff(request, logger, what="messages.list")
        all_messages.extend(resp.get('messages', []))
        page_token = resp.get('nextPageToken')
        if not page_token:
            break
    logger.debug(f"Listed {len(all_messages)} total message(s) for query: {query}")
    return all_messages


def _is_retryable_http_error(exc):
    status = getattr(exc, 'status_code', None) or getattr(getattr(exc, 'resp', None), 'status', None)
    return status in (403, 429, 500, 503)


def batch_fetch_messages(gmail_service, message_briefs, logger, batch_size=20,
                          inter_chunk_delay=0.5, max_retry_rounds=5):
    fetched = {}
    pending = list(message_briefs)

    for round_num in range(1, max_retry_rounds + 1):
        round_errors = {}

        def make_callback(msg_id):
            def callback(request_id, response, exception):
                if exception is not None:
                    round_errors[msg_id] = exception
                else:
                    fetched[msg_id] = response
            return callback

        for i in range(0, len(pending), batch_size):
            chunk = pending[i:i + batch_size]
            batch = gmail_service.new_batch_http_request()
            for msg_brief in chunk:
                msg_id = msg_brief['id']
                batch.add(
                    gmail_service.users().messages().get(userId='me', id=msg_id, format='full'),
                    callback=make_callback(msg_id)
                )
            execute_with_backoff(batch, logger, what=f"batch fetch round {round_num}")
            if inter_chunk_delay:
                time.sleep(inter_chunk_delay)

        retryable_ids = {msg_id for msg_id, exc in round_errors.items() if _is_retryable_http_error(exc)}
        if not retryable_ids:
            break

        pending = [m for m in pending if m['id'] in retryable_ids]
        if round_num < max_retry_rounds:
            time.sleep((2 ** round_num) + random.uniform(0, 1))
            batch_size = max(5, batch_size // 2)

    return fetched


def get_or_create_label_id(service, label_name, logger):
    results = execute_with_backoff(service.users().labels().list(userId='me'), logger, what="labels.list")
    for label in results.get('labels', []):
        if label['name'].lower() == label_name.lower():
            return label['id']
    created = execute_with_backoff(
        service.users().labels().create(userId='me', body={'name': label_name}),
        logger, what="labels.create"
    )
    return created['id']


def get_existing_sheet_data(sheets_service, logger):
    request = sheets_service.spreadsheets().values().get(spreadsheetId=SPREADSHEET_ID, range=RANGE_NAME)
    result = execute_with_backoff(request, logger, what="sheets values.get")
    return result.get('values', [])


def plan_row_action(existing_rows, rows_to_append, new_row, company, title, message_id, logger):
    # 1. Check exact MessageID match in Google Sheets
    for idx, row in enumerate(existing_rows):
        if len(row) >= 8 and row[7] and row[7] == message_id:
            return 'update', idx + 1, "MessageID"

    clean_company = company.strip().lower()
    clean_title = title.strip().lower()

    if clean_company not in ("needs review", "unknown company", ""):
        # 2. Check fuzzy match against existing Google Sheets entries
        for idx, row in enumerate(existing_rows):
            if len(row) >= 3:
                row_title = row[1].strip().lower()
                row_company = row[2].strip().lower()
                
                if (clean_company in row_company or row_company in clean_company) and \
                   (clean_title in row_title or row_title in clean_title or clean_title == "unknown title" or row_title == "unknown title"):
                    return 'update', idx + 1, "fuzzy match"

        # 3. Check fuzzy match within rows queued during this run
        for idx, row in enumerate(rows_to_append):
            row_title = row[1].strip().lower()
            row_company = row[2].strip().lower()
            
            if (clean_company in row_company or row_company in clean_company) and \
               (clean_title in row_title or row_title in clean_title or clean_title == "unknown title" or row_title == "unknown title"):
                # Enrich queue entry if missing info
                if row[1] == "Unknown Title" and title != "Unknown Title":
                    row[1] = title
                if row[2] == "Needs Review" and company != "Needs Review":
                    row[2] = company
                return 'merged_in_queue', None, "queued match"

    return 'append', None, None


def flush_sheet_writes(sheets_service, cell_updates, rows_to_append, logger):
    if cell_updates:
        request = sheets_service.spreadsheets().values().batchUpdate(
            spreadsheetId=SPREADSHEET_ID,
            body={'valueInputOption': 'USER_ENTERED', 'data': cell_updates}
        )
        execute_with_backoff(request, logger, what="sheets batchUpdate")
        logger.info(f"Flushed {len(cell_updates)} cell update(s) in a single batchUpdate call.")

    if rows_to_append:
        request = sheets_service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range=RANGE_NAME,
            valueInputOption='USER_ENTERED',
            body={'values': rows_to_append}
        )
        execute_with_backoff(request, logger, what="sheets append")
        logger.info(f"Flushed {len(rows_to_append)} new row(s) in a single append call.")


def main():
    logger = setup_logging()
    logger.info("Script starting...")

    gmail_service = get_gmail_service()
    sheets_service = get_sheets_service()

    processed_label_id = get_or_create_label_id(gmail_service, PROCESSED_LABEL, logger)
    existing_rows = get_existing_sheet_data(sheets_service, logger)

    query_applied = f'label:"{APPLIED_LABEL}" -label:"{PROCESSED_LABEL}"'
    query_declined = f'label:"{DECLINED_LABEL}" -label:"{PROCESSED_LABEL}"'

    applied_msgs = list_all_messages(gmail_service, query_applied, logger)
    declined_msgs = list_all_messages(gmail_service, query_declined, logger)

    messages = [(msg, 'APPLIED') for msg in applied_msgs] + [(msg, 'DECLINED') for msg in declined_msgs]

    if not messages:
        logger.info("No new job search emails found matching criteria.")
        return

    logger.info(f"Found {len(messages)} new message(s) to process.")

    briefs = [m for m, _ in messages]
    fetched = batch_fetch_messages(gmail_service, briefs, logger)

    cell_updates = []
    rows_to_append = []
    processed_ids = []

    for msg_brief, forced_status in messages:
        msg_id = msg_brief['id']
        msg = fetched.get(msg_id)
        if msg is None:
            logger.warning(f"Skipping message {msg_id} - batch fetch failed for it.")
            continue

        headers = msg['payload'].get('headers', [])
        date_raw = next((h['value'] for h in headers if h['name'].lower() == 'date'), 'Unknown Date')
        date = parse_email_date(date_raw)
        subject = next((h['value'] for h in headers if h['name'].lower() == 'subject'), '')
        from_header = next((h['value'] for h in headers if h['name'].lower() == 'from'), '')

        raw_email_body = extract_email_body(msg['payload']) or msg.get('snippet', '')
        gmail_link = build_gmail_link(msg_id)

        logger.info(f"--- Processing Email ID: {msg_id} ---")
        logger.info(f"  Date:    {date}")
        logger.info(f"  From:    {from_header}")
        logger.info(f"  Subject: {subject}")
        logger.info(f"  Snippet: {raw_email_body[:120].replace(chr(10), ' ')}...")

        start_time = time.time()
        title, company, source, notes = extract_metadata_with_llm(subject, raw_email_body, from_header, logger)
        elapsed = time.time() - start_time

        logger.info(f"  LLM Result ({elapsed:.2f}s) -> Title: '{title}' | Company: '{company}' | Source: '{source}' | Notes: '{notes}'")

        contact_email = from_header
        url = ""
        # 10 Columns: Date, Title, Company, Email, URL, Status, Source, MessageID, Notes, Gmail Link
        row_data = [date, title, company, contact_email, url, forced_status, source, msg_id, notes, gmail_link]

        action, row_index, match_method = plan_row_action(
            existing_rows, rows_to_append, row_data, company, title, msg_id, logger
        )

        if action == 'update':
            current_row = existing_rows[row_index - 1]
            while len(current_row) < 10:
                current_row.append('')

            current_row[5] = forced_status
            if not current_row[7]:
                current_row[7] = msg_id

            cell_updates.append({'range': f'Applied!F{row_index}', 'values': [[forced_status]]})
            cell_updates.append({'range': f'Applied!H{row_index}', 'values': [[msg_id]]})
            logger.info(f"Queued status update to {forced_status} for row {row_index} ({company} - {title})")

            # Stream update to local CSV backup
            append_to_csv(row_data, logger)

        elif action == 'append':
            rows_to_append.append(row_data)
            logger.info(f"Queued new {forced_status} entry: {company} - {title}")

            # Stream append to local CSV backup
            append_to_csv(row_data, logger)

        elif action == 'merged_in_queue':
            logger.info(f"Merged duplicate email {msg_id} into queued append batch ({company} - {title})")

        processed_ids.append(msg_id)

    flush_sheet_writes(sheets_service, cell_updates, rows_to_append, logger)

    if processed_ids:
        request = gmail_service.users().messages().batchModify(
            userId='me',
            body={'ids': processed_ids, 'addLabelIds': [processed_label_id]}
        )
        execute_with_backoff(request, logger, what="gmail batchModify")
        logger.info(f"Marked {len(processed_ids)} message(s) as processed in a single batchModify call.")

    logger.info(f"Script finished execution successfully. Local CSV backup written to '{CSV_PATH}'.")

    archive_old_files(logger)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        try:
            logging.getLogger('jd_gmail_log').exception(f"CRITICAL ERROR ENCOUNTERED: {e}")
        except Exception:
            print(f"\nCRITICAL ERROR ENCOUNTERED: {e}")
        import traceback
        traceback.print_exc()