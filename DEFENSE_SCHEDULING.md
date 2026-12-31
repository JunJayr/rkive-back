# Defense scheduling

The assigned adviser sets the defense date, start and end times, and venue or meeting link as part of endorsing a Concept, Proposal, or Final defense.

## Behavior

- Endorsing a defense reserves a tentative slot and starts panel review. Publication requires approval and the signed-form checks.
- `GET /api/staff/calendar/` accepts optional inclusive `from` and `to` dates and a `scope`. Admin has read-only `institution` access; `college` respects Dean department configuration; `department` uses the Head's department; `personal` uses current adviser and panel assignments. The default `all` combines only the caller's permitted scopes.
- The staff calendar includes active tentative reservations. The existing published schedule feed and signed PDF rules are unchanged.
- Returning a submission requires remarks and does not reserve a slot.
- Scheduling checks for conflicts before publishing. Back-to-back bookings are allowed, and venue names and meeting links are compared without regard to letter case or repeated whitespace.
- Moving an endorsed defense requires a reason.
- After final approval, the approving Dean can authorize a reissued signed PDF when calendar details are revised.
- Schedule changes are kept as revisions for the current attempt.

## Rooms and availability

- Admin registers rooms with seating capacity, can close or reopen rooms, and can block individual time intervals. Room names are stable because signed forms and legacy reservations store the venue as text. Capacity is informational.
- Staff can query `/api/staff/venues/` with `date`, `start_time` and optional `end_time`. Busy rooms reveal no booking details. Only the assigned adviser can exclude their own application while checking a move.
- `/api/staff/blocks/` lists room closures for Admin and personal unavailability for Panel/Adviser accounts. Blocks cannot overlap an existing reservation for the same resource.
- Endorsement and rescheduling recheck the room, adviser and panel after acquiring the shared booking lock. Times use the existing campus wall clock. A missing end time reserves only the start. Custom venues and meeting URLs remain supported.

## Academic periods

Admin defines inclusive semester dates in Academic Years. The starting year identifies an academic year, and semester names are configurable. The current semester follows the Django server date. Staff can list periods at `GET /api/staff/periods/`. Admin can create or edit them by posting to the collection or the individual ID. Changes are audited.

Staff queries can use `period=term:<id>` or `period=year:<starting year>`. Years combine configured semesters and exclude gaps. Omitting the filter returns all permitted records, including undated records. Edits change filter results without changing source records.

- Calendars use the scheduled defense date. Application and nomination reports use submission date, falling back to creation. Manuscripts use upload date. Pending review counts use review row creation.
- The faculty directory and assigned student lists filter the latest accessible group record. They show current roles and statuses, not historical assignment snapshots.
- Date filters never change access rights, approval eligibility, reminders, or signature requirements.

## Implementation

- Backend logic lives in `users/workflow_services.py` and `users/workflow_views.py`, with coverage in `users/test_defense_scheduling.py`.
- Frontend scheduling controls live in `components/common/workflow/DefenseScheduleFields.tsx` and the shared review drawers.
