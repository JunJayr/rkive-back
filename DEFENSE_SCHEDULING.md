# Defense scheduling

The assigned adviser sets a date, local start and end times, and venue in the
existing Concept, Proposal or Final review drawer. Endorsement publishes the
schedule and starts panel review. Returning a submission requires remarks and
does not reserve a slot.

## Deployment

- No schema migration is required. Schedule revisions use `DefenseSchedule`;
  `AuditLog` retains reasons, reissue authorizations and PDF issuance records.
  Retain these logs and back up `MEDIA_ROOT/generated_documents` together.
- The default installation treats all departments as one college. For multiple
  colleges, set `DEAN_DEPARTMENTS` to a JSON mapping of Dean login emails to
  department names or codes, for example
  `{"dean@example.edu":["BSIT","BSCS"]}`. Unlisted Deans then have no
  college-wide access. Separately assigned faculty roles keep their own scope.
- PDF export uses `soffice` on the server's PATH or, on Windows, an installed
  Microsoft Word instance accessible to the application account through
  pywin32. Install the template fonts on the export host. Conversion failures
  block export. Check the deployed fonts, page breaks and signatures using
  each of the three templates before releasing forms.
- Older applications with only student-entered date and venue text do not
  have an authoritative reservation. Review them before rollout. A signed
  download requires a confirmed schedule for the current attempt.

## API

`POST /api/applications/{id}/endorse/` accepts, for example:

```json
{
  "endorsed": true,
  "stage": "proposal",
  "attempt": 1,
  "schedule": {
    "date": "2030-06-10",
    "start_time": "09:00",
    "end_time": "10:30",
    "venue_or_link": "Room 101"
  }
}
```

Use `POST /api/applications/{id}/schedule/` with `check_only: true` and the
same `schedule` object to check availability without saving. Endorsement and
rescheduling repeat the check. Back-to-back bookings are allowed. Venue names
and meeting links are compared after case folding and whitespace normalization.

To move an endorsed defense, send `attempt`, the current `schedule_id`, a
nonblank `reason` and the complete new `schedule` to
`POST /api/applications/{id}/schedule/reschedule/`. Refresh after a 409.
`GET /api/applications/{id}/schedule/` includes the revisions for that attempt.

After final approval, the original approving Dean can authorize a revised
signed PDF from the calendar details. This posts `{"authorize_reissue":true}`
to `/api/schedules/{schedule_id}/confirm/`. The action only authorizes that
revision. It cannot create, move or confirm a booking.
