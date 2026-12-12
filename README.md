# Invoice pipeline

## Local PostgreSQL

Install Docker Desktop and Python, then run these PowerShell commands from
the project directory:

1. If `.env` does not exist, run `Copy-Item .env.example .env`.
2. Set `POSTGRES_PASSWORD` in `.env` to a long, random password containing
   only letters and digits. `DATABASE_URL` expands this value automatically.
   The password initializes a new PostgreSQL volume; changing it later does
   not change the password stored in an existing database.
3. Install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

4. Start Docker Desktop, then start PostgreSQL:

   ```powershell
   docker compose up -d --wait postgres
   ```

5. Create the tables and insert/read a sample invoice:

   ```powershell
   .\.venv\Scripts\python.exe demo_db.py
   ```

PostgreSQL is available only on the local machine at port 5433, with database
and user both named `invoices`. Set `POSTGRES_PORT` in `.env` to change the host
port. The application runs on the host; if it is run in a container on the same
Compose network, use hostname `postgres` and port `5432` in `DATABASE_URL`.

Stop PostgreSQL with `docker compose down`. Data remains in the named volume;
do not use `docker compose down -v` unless you intend to delete that data.
Existing SQLite data is not migrated or deleted.

For an existing PostgreSQL server, set `DATABASE_URL` to
`postgresql+psycopg://USER:PASSWORD@HOST:5432/DATABASE` (URL-encode special
characters in credentials). The database must already exist; the application
creates missing tables in the configured database, but does not create databases.

## Database schema and existing data

This version expects a fresh database. The review screen and `demo_db.py`
create missing tables, but do not modify existing tables or migrate old data.
If an existing table is missing required columns, startup fails with an error.
Configure a new empty PostgreSQL database using `DATABASE_URL` (or create a
separate Compose database) rather than deleting an existing database or volume.
For Compose, set `POSTGRES_DB` in `.env` to the new database name. PostgreSQL
creates that database automatically only when initializing a new data volume;
for an existing volume, create the new database separately first. For example:

```powershell
docker compose up -d --wait postgres
docker compose exec postgres createdb -U invoices invoices_fresh
```

Then set `POSTGRES_DB=invoices_fresh` in `.env`. If you also run the app on
the host, update `DATABASE_URL` to use the same database name. This creates a
separate database; it does not delete or copy data from the old one.

Review decisions retain before/after JSON and reviewer
information in `review_events`. Database triggers block ordinary updates and
deletes of these events, but do not protect against a database administrator.

The application uses a PostgreSQL-backed intake queue and per-attempt
processing history. The queue is built into PostgreSQL; no separate broker is
required.

## End-to-end invoice processing

Start the local OpenAI-compatible model service and make the configured model
available. For Ollama, for example:

```powershell
ollama pull qwen2.5:7b
ollama serve
```

The model service is separate from this Compose file. `LLM_BASE_URL` configures
the endpoint for a worker running directly on the host. Docker Desktop workers
use `LLM_BASE_URL_CONTAINER`, defaulting to `host.docker.internal`; set this to
your trusted local model endpoint. Keep invoice data on a trusted local
endpoint; the application sends OCR text to whichever endpoint you configure.

The worker watches `data\inbox` by polling every two seconds and also scans it
when starting. Drop only completed files there. If another process writes the
file, write a temporary filename such as `invoice.pdf.part` and atomically
rename it to `invoice.pdf` in that same folder only after the write finishes.
Temporary files are ignored. Supported final extensions are PDF, JPG/JPEG, and
PNG; a mismatched file signature, unreadable file, or unsupported type is
preserved under `data\rejected` and recorded in PostgreSQL.

The worker checks the configured size, image-pixel, and PDF-page limits, stores
a SHA-256-addressed original under `data\invoices`, then creates a durable
PostgreSQL job. Identical file contents are preserved under `data\duplicates`
without creating another job. The original inbox file is not removed until the
document and job have committed to PostgreSQL, so a restart can retry intake.
Do not delete the archive or database volume if you need the original invoice.

The worker extracts text from text PDFs, locally OCRs scanned PDF pages and
JPEG/PNG images, and sends the extracted text to the configured structured
invoice model. A PostgreSQL lease and heartbeat protect active jobs; expired
work can be retried after a worker crash. Connection, timeout, and server
failures retry with exponential delay up to `MAX_PROCESSING_ATTEMPTS`. Other
extraction or parsing failures become visible review items. The worker stores
extracted text, raw model output, model name, validation issues, and per-attempt
status in PostgreSQL.

Validation uses decimal values and checks line amount versus quantity/rate,
subtotal versus line sums, tax components versus GST rates, total versus
subtotal plus tax, and CGST/SGST versus IGST based on supplier/buyer GSTIN
state codes. Missing buyer GSTIN, arithmetic discrepancies, duplicate supplier
GSTIN plus invoice number, invalid model output, and disabled auto-acceptance
are routed to the review screen. Discounts, freight, cess, reverse charge and
other invoice-specific adjustments are not modelled and can produce review
exceptions. A text PDF page that has an incomplete but nonempty text layer is
not automatically OCRed.

Automatic acceptance is **off by default**. With no tolerance configured,
invoices remain in review even if their extracted fields pass exact arithmetic
checks. Only enable it after reviewing representative labeled invoices and
agreeing on an INR tolerance:

```dotenv
AUTO_ACCEPT_ENABLED=true
AMOUNT_TOLERANCE=0.01
```

The example `0.01` is illustrative, not an accounting recommendation. Configure
the amount that matches your business policy. The checks cannot prove that the
model transcribed the document correctly. Keep auto-acceptance off until you
have measured field accuracy and the false-acceptance rate on your own invoices.

## Run the review screen with Docker

After configuring `.env` and starting the local model service, start Docker
Desktop and run:

```powershell
docker compose up -d --build
```

Open `http://localhost:8501`, then place invoices in `data\inbox`. Compose
starts three services: PostgreSQL, the local folder-polling worker, and the
review UI. The UI mounts the archive read-only. The worker uses one process by
default; PostgreSQL row locks allow additional worker instances, but benchmark
CPU, memory, model capacity, and storage before scaling. The review queue loads
50 items per page.

PostgreSQL retains its data in the existing named volume. Stop the services with
`docker compose down`; this does not delete the database volume.

The image contains application code and dependencies, not `.env`, the local
virtual environment, or invoice files. Compose passes the database connection
to the review container at runtime; its environment is visible to anyone with
Docker access. Keep `.env` private and limit access to the Docker daemon. Do
not use real credentials in `.env.example` or commit `.env`.

The review port is published only on the host's loopback interface. The
container listens on all of its own network interfaces so Docker can forward
that port; other containers on the same Docker network can also reach it.
Do not expose it to untrusted users or networks: there is no authentication.
Reviewer names are self-reported, so this is not a shared-user security model.

## Run locally without Docker

With PostgreSQL and the configured local model service running, set their URLs in
`.env`, then start the background worker and review screen in separate
PowerShell terminals:

```powershell
.\.venv\Scripts\python.exe -m pipeline.worker
```

```powershell
.\.venv\Scripts\python.exe -m streamlit run app\review.py
```

Select a pending invoice, enter your name, and edit its extracted JSON if needed.
Approving validates the invoice schema and selected arithmetic/GST rules before
saving the invoice and its lines, updating the job, and recording an append-only
before/after review event in one transaction. Validation failures leave the item
pending and display the issues to correct. Duplicate supplier/invoice numbers
are rejected.
Rejecting updates the job and records the same audit information. Source
previews are restricted to files under `data\invoices`; PDFs show their first
page.

By default, Streamlit listens only on `127.0.0.1` when run from the project
directory. Do not override that setting for shared access until authentication
and authorization are in place.

Schema validation checks types and Indian GST shape; the worker's separate
business checks handle selected arithmetic and GST calculations. Only use this
screen in a trusted environment: reviewer identity is self-reported and the app
does not provide authentication.

## Manual backup and restore

The database and archived invoice files are stored separately. Back up both,
keep the backup outside the project directory, and verify restores periodically.
The following backs up the default Compose database (`invoices`) and archive.
Change the database name if `POSTGRES_DB` is different:

```powershell
$backupDir = Join-Path $env:USERPROFILE "invoice-backups"
New-Item -ItemType Directory -Force $backupDir | Out-Null
docker compose stop review worker
try {
    docker compose exec -T postgres pg_dump -U invoices -d invoices -Fc -f /tmp/invoices.dump
    if ($LASTEXITCODE -ne 0) { throw "Database backup failed." }
    docker compose cp postgres:/tmp/invoices.dump (Join-Path $backupDir "invoices.dump")
    if ($LASTEXITCODE -ne 0) { throw "Could not copy the database backup." }
    Copy-Item -LiteralPath .\data\invoices -Destination (Join-Path $backupDir "invoices") -Recurse
} finally {
    docker compose start review worker
}
```

To restore without overwriting the current database, create a new database and
restore the dump there. Restore the matching archive files as well:

```powershell
docker compose exec postgres createdb -U invoices invoices_restore
docker compose cp (Join-Path $backupDir "invoices.dump") postgres:/tmp/invoices.dump
docker compose exec -T postgres pg_restore -U invoices -d invoices_restore /tmp/invoices.dump
New-Item -ItemType Directory -Force .\data\invoices | Out-Null
Copy-Item -Path (Join-Path $backupDir "invoices\*") -Destination .\data\invoices -Recurse
```

Then set `POSTGRES_DB=invoices_restore` in `.env`, update the host
`DATABASE_URL` if applicable, and recreate the review and worker services.
Keep the original database and volume until the restored instance is verified.
These are manual instructions, not an automated backup schedule or recovery
guarantee.

## Current operational limits

- The polling worker is a small, single-machine design. Thousands of invoices
  per day have not been benchmarked; no throughput or processing-time guarantee
  is established.
- Retention, disk quotas, backup scheduling, and recovery targets must be
  decided and operated outside this application.
- There is no authentication, user management, permission model, external
  integration, automatic image enhancement, or OCR confidence threshold.
- Successful arithmetic validation does not establish OCR or model accuracy.
- Do not run automatic acceptance until the intended tax/rounding policy and
  false-acceptance rate have been validated by your business.
