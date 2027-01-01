# Daktari Appointment System

A single-clinic appointment MVP with a clinic dashboard, doctor workspace, and patient portal.

## Run locally

Requires Python 3.10 or newer. The app uses only the Python standard library.

```powershell
python server.py
```

Open <http://127.0.0.1:8000>. SQLite data is created outside the synced project folder: `%LOCALAPPDATA%\Daktari\daktari.sqlite3` on Windows or `~/.local/share/Daktari/daktari.sqlite3` elsewhere. Set `DAKTARI_DB` to choose another path.

## Demo accounts

| Role | Email | Password |
| --- | --- | --- |
| Clinic administrator | `admin@lakeview.test` | `Clinic123!` |
| Doctor | `aisha@lakeview.test` | `Doctor123!` |
| Patient | `amina@lakeview.test` | `Patient123!` |

Other seeded doctors use `Doctor123!`; other seeded patients use `Patient123!`. Demo users can change their password after signing in. Patients can also create an account from the sign-in screen.

## Included

- SQLite-backed clinic, patient, doctor, appointment, and reminder records
- Sign-in, patient registration, role-scoped screens, password changes, and clinic-local sessions
- Appointment booking with doctor hours, 30-minute slots, past-time checks, and double-booking prevention
- Appointment status transitions, patient cancellation, and patient rescheduling
- Patient and doctor profile management, including clinic days and hours
- SMS and email reminder queue with two-hour and 24-hour schedules
- Clinic dashboard metrics, patient history, and browser-based search and status filters

## Reminder delivery

Reminder records are queued automatically when an eligible patient books or reschedules. Email delivery uses SMTP; SMS delivery uses Twilio. Configure these environment variables before starting the server:

- `DAKTARI_SMTP_HOST`, `DAKTARI_SMTP_PORT` (defaults to `587`), `DAKTARI_SMTP_USER`, `DAKTARI_SMTP_PASSWORD`, and `DAKTARI_SMTP_FROM`
- `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_FROM_NUMBER`

Without provider credentials, reminders remain queued and are not sent. Keep credentials outside the repository.

## Scope

This is a local, single-clinic MVP. It is not configured for public internet access: deploy behind HTTPS, configure secure cookies, set backups and monitoring, and complete the privacy and security work required for the clinic before using real patient data. Password recovery, email verification, multi-clinic administration, and calendar integrations are not included yet.

The server uses the machine’s local time for clinic appointments. Set the host machine to the clinic’s time zone (Africa/Nairobi for the demo).
