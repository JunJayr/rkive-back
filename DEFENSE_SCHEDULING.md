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

## Implementation

- Backend logic lives in `users/workflow_services.py` and `users/workflow_views.py`, with coverage in `users/test_defense_scheduling.py`.
- Frontend scheduling controls live in `components/common/workflow/DefenseScheduleFields.tsx` and the shared review drawers.
