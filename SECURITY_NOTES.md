# Security cleanup notes

Credentials were committed before environment-based configuration. No values are
recorded here; rotate anything listed below. The committed database copies and
user-uploaded signature files must also be treated as exposed.

## Credentials to rotate

- `DJANGO_SECRET_KEY` (Django signing secret)
- `EMAIL_HOST_PASSWORD` (SMTP account password)
- `EMAIL_HOST_USER` / `DEFAULT_FROM_EMAIL` (SMTP account identity, review and rotate if reusable)

## Exposed artifacts to review

- `db.sqlite3`
- `db.sqlite3.bak-20261215-020026`
- `media/profile_signatures/user_16_dafb1f4b8fb3.png`
- `media/profile_signatures/user_1_6ea737fa58e1.png`
- `media/profile_signatures/user_3_8a8a22f0cf13.png`

These remain locally unchanged but were removed from Git tracking.
