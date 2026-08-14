# JD Gmail Log

Automated Gmail-to-Google-Sheets job application tracker with local LLM extraction, duplicate detection, status synchronization, and resilient API processing.

## Overview

`jd-gmail-log` monitors Gmail for job-search application emails and synchronizes them with a centralized Google Sheets application tracker.

The application identifies new **APPLIED** and **DECLINED** messages using Gmail labels, extracts structured job metadata from each email, and updates or creates the corresponding application record in Google Sheets.

A locally hosted Ollama model performs the primary metadata extraction, with a regex-based fallback when the LLM is unavailable.

The result is a lightweight, automated application-tracking pipeline that turns unstructured email into structured job-search records without requiring a cloud-based LLM.

## Architecture

```text
                         Gmail
                           │
              ┌────────────┴────────────┐
              │                         │
        APPLIED emails            DECLINED emails
              │                         │
              └────────────┬────────────┘
                           ▼
                   Gmail API Search
                           │
                           ▼
                  Batched Message Fetch
                           │
                           ▼
                 Email Body Extraction
                           │
                           ▼
                ┌──────────────────────┐
                │   Local Ollama LLM   │
                │   qwen2.5:7b-instruct│
                └──────────┬───────────┘
                           │
                    Structured JSON
                           │
                           ▼
                Application Metadata
                           │
             ┌─────────────┴─────────────┐
             │                           │
       Existing record              New record
             │                           │
             ▼                           ▼
       Status update                 Append row
             │                           │
             └─────────────┬─────────────┘
                           ▼
                    Google Sheets
                           │
                           ├── Gmail Link
                           │
                           └── Local CSV Backup
```

## Features

* Gmail API integration
* Google Sheets API integration
* OAuth 2.0 authentication
* Local Ollama LLM processing
* Structured JSON extraction
* Regex fallback when LLM processing fails
* APPLIED status tracking
* DECLINED status tracking
* Gmail processed-message labeling
* Duplicate detection using Gmail Message IDs
* Fuzzy application matching
* In-run duplicate merging
* Status reconciliation
* Direct Gmail message links
* Local CSV backup
* Timestamped execution logs
* Gmail API pagination
* Gmail batch message retrieval
* Google API retry/backoff handling
* Batched Google Sheets writes
* Batched Gmail label updates
* Configurable LLM timeout
* Failure-tolerant message processing

## Data Flow

Each execution follows the same basic pipeline:

1. Authenticate with Gmail and Google Sheets.
2. Ensure the processed Gmail label exists.
3. Read the existing application records from Google Sheets.
4. Search Gmail for unprocessed APPLIED messages.
5. Search Gmail for unprocessed DECLINED messages.
6. Fetch matching messages in batches.
7. Extract the email date, sender, subject, and body.
8. Send the relevant email content to the local Ollama model.
9. Parse the structured response.
10. Fall back to regex extraction if LLM processing fails.
11. Determine whether the application already exists.
12. Update an existing application or queue a new row.
13. Write a local CSV backup.
14. Batch-write changes to Google Sheets.
15. Mark successfully processed Gmail messages.

## Gmail Labels

The application uses three Gmail labels:

```text
_ _ JOB SEARCH/a APPLIED
_ _ JOB SEARCH/a DECLINED
_ _ JOB SEARCH/IC
```

The first two labels determine which messages should be processed.

The `PROCESSED_LABEL` prevents already handled messages from being processed again.

The application automatically creates the processed label if it does not already exist.

## Application Status Tracking

The application treats the Gmail label as the authoritative status for incoming messages.

### APPLIED

Messages under the APPLIED label are synchronized with:

```text
Status = APPLIED
```

### DECLINED

Messages under the DECLINED label are synchronized with:

```text
Status = DECLINED
```

When a new message corresponds to an existing application, the existing Google Sheets record is updated rather than creating another application row.

## Duplicate Detection

Duplicate handling occurs at multiple levels.

### 1. Exact Gmail Message ID

The Google Sheets `MessageID` column is checked first.

If the message ID already exists, the existing row is updated.

### 2. Fuzzy Application Matching

If there is no exact Message ID match, the application compares:

* Company
* Job title

Partial matches are supported in both directions.

This allows related emails from the same application to converge on a single application record.

### 3. Same-Run Duplicate Detection

Messages queued during the current execution are also compared before being appended.

If a duplicate is detected, the queued record can be enriched with information missing from the earlier record.

This prevents a single execution from generating multiple rows for the same application.

## Local LLM Processing

Metadata extraction is performed locally through Ollama.

Default configuration:

```text
Host:  http://localhost:11434/api/generate
Model: qwen2.5:7b-instruct
Timeout: 30 seconds
```

The LLM receives:

* Sender
* Subject
* Email body snippet

The body is limited to the first 2,500 characters before being passed to the model.

### Extracted Fields

The extraction schema includes:

```text
title
company
source
category
notes
```

Supported email categories include:

```text
application_confirmation
recruiter_followup
cold_outreach
rejection
interview_request
status_update
other
```

The model is specifically instructed to distinguish the actual hiring company from the job board or ATS handling the application.

For example, platforms such as LinkedIn, Indeed, Greenhouse, Workday, and Ashby should not be returned as the employer unless they are actually the hiring organization.

## LLM Failure Handling

LLM processing is not a single point of failure.

If the Ollama request fails, returns invalid JSON, or otherwise raises an exception, the application falls back to a regex-based extraction strategy.

The fallback extracts:

* Job title
* Company when identifiable from the subject
* Source based on the sender's domain

The resulting record is marked in the notes so that it can be manually reviewed.

## Gmail Processing

Gmail message searches use pagination and retrieve up to 500 messages per API request.

Messages are then fetched using Gmail batch HTTP requests rather than issuing an individual API request for every message.

This significantly reduces API-call overhead when processing larger batches.

## Retry and Backoff

Google API operations use retry-aware exponential backoff.

Retryable HTTP statuses include:

```text
403
429
500
503
```

The retry delay combines exponential backoff with random jitter:

```text
2^attempt + random jitter
```

Batch message retrieval also progressively reduces batch size when retryable failures continue.

This helps the application recover from transient API failures and rate limiting without immediately terminating the entire run.

## Google Sheets Integration

Application records are synchronized to a Google Sheet using columns:

```text
A  Date
B  Title
C  Company
D  Email
E  URL
F  Status
G  Source
H  MessageID
I  Notes
J  Gmail Link
```

The Gmail Link provides a direct URL back to the source message, making the spreadsheet record traceable to the original email.

### Batched Writes

Updates and new records are accumulated during processing.

Existing records are written using `batchUpdate`, while new applications are appended in a single append operation.

This avoids making a separate Sheets API request for every processed email.

## Local CSV Backup

Every processed application is also written to:

```text
logs/processed_applications.csv
```

The CSV contains the same ten application-tracking fields used by Google Sheets.

This provides a local fallback copy of processed records and makes the pipeline less dependent on the availability of Google Sheets.

## Logging

Each execution creates a timestamped log file under:

```text
logs/
```

Example:

```text
logs/jd_gmail_log_20260809_183000.log
```

The application maintains separate console and file logging levels:

* Console: `INFO`
* File: `DEBUG`

This allows normal executions to remain readable while retaining detailed diagnostic information for troubleshooting.

## Authentication

The application uses Google OAuth 2.0.

Expected credential files:

```text
secrets/
├── credentials.json
└── token.json
```

`credentials.json` contains the Google OAuth client configuration.

`token.json` contains the locally stored authorized credentials generated after the initial OAuth flow.

The application requests access to:

```text
https://www.googleapis.com/auth/gmail.modify
https://www.googleapis.com/auth/spreadsheets
```

## Requirements

* Python 3.9+
* Google account
* Gmail API enabled
* Google Sheets API enabled
* Google OAuth client credentials
* Ollama
* `qwen2.5:7b-instruct` or another compatible local model

## Python Dependencies

Install the required packages:

```bash
pip install requests google-auth google-auth-oauthlib google-api-python-client
```

## Ollama Setup

Install and start Ollama, then pull the configured model:

```bash
ollama pull qwen2.5:7b-instruct
```

The application expects Ollama to be available at:

```text
http://localhost:11434
```

The model and endpoint can be changed in the configuration section of the application.

## Configuration

The primary configuration is defined near the top of the application:

```python
APPLIED_LABEL
DECLINED_LABEL
PROCESSED_LABEL

SPREADSHEET_ID
RANGE_NAME

TOKEN_PATH

LOG_DIR
CSV_PATH

OLLAMA_URL
OLLAMA_MODEL
OLLAMA_TIMEOUT
```

### Security Note

Google credentials and OAuth tokens should **never be committed to Git**.

The `secrets/` directory should be excluded through `.gitignore`.

Likewise, application logs and CSV exports may contain personal or employment-related information and should be treated as private data.

## Running

Run the application with:

```bash
python jd_gmail_log.py
```

The application will:

1. Authenticate with Google if required.
2. Locate new application emails.
3. Extract their metadata.
4. Synchronize the records.
5. Mark successfully processed Gmail messages.
6. Write local logs and CSV backup data.

## Error Handling

The pipeline is designed so that a failure affecting one layer does not necessarily destroy the entire run.

Examples include:

* Gmail API retry/backoff
* Batch-fetch retry handling
* LLM-to-regex fallback
* Missing email-body fallback to Gmail snippets
* Per-message fetch failure isolation
* Google Sheets batched writes
* Local CSV backup
* Timestamped diagnostic logging

A failed Gmail message fetch is logged and skipped while the remaining successfully fetched messages continue through the processing pipeline.

## Engineering Highlights

This project demonstrates several practical backend engineering patterns:

### API Integration

Integrates multiple Google APIs:

* Gmail API
* Google Sheets API

### Local AI Integration

Uses a locally hosted LLM rather than requiring a third-party AI API.

### Structured LLM Output

Constrains model output using a JSON schema rather than relying on free-form text.

### Resilient Processing

Uses:

* Retry logic
* Exponential backoff
* Jitter
* Batch requests
* Progressive batch-size reduction
* Fallback extraction

### Data Reconciliation

Combines exact identifiers with fuzzy matching to reconcile multiple messages belonging to the same application.

### Idempotent Processing

Gmail labels and Message IDs provide mechanisms for preventing the same email from repeatedly generating new records.

### Dual Persistence

Google Sheets provides the primary tracking interface while a local CSV provides an independent backup.

### Traceability

Each application record retains the originating Gmail Message ID and a direct Gmail URL.

## Limitations

This is intentionally a personal automation tool rather than a generalized job-management platform.

Current limitations include:

* Google Sheets is used as the primary datastore.
* Job/application matching is based primarily on company and title similarity.
* The LLM processes a limited email-body snippet.
* Regex fallback extraction is intentionally conservative.
* Ollama must be available locally for full metadata extraction.
* The application currently processes email statuses represented by the configured Gmail labels.
* The spreadsheet ID and labels are configured directly in the application.

## Project Status

🚧 **Active personal automation project**

The project is designed around an evolving real-world job-search workflow. Matching rules, extraction prompts, status handling, and resilience behavior can be refined as new email formats and application scenarios appear.

## License

No license has currently been specified for this repository.
