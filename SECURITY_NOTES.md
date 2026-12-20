# Security notes

## Reporting

Report suspected vulnerabilities or exposed secrets privately to the maintainers. Do not post credentials, personal data, signatures, or database contents in public issues, discussions, or pull requests.

## Repository hygiene

- Never commit `.env` files, SQLite databases or backups, or uploaded signatures and academic documents.
- If credentials or private files are exposed, rotate `DJANGO_SECRET_KEY`, SMTP credentials, and any other affected secrets. Treat exposed database copies and uploaded signatures as compromised.
- Removing a file from the latest commit does not remove it from Git history. Purging history requires maintainer approval.

## Deployment

- Set `DJANGO_DEBUG=False`, a unique `DJANGO_SECRET_KEY`, explicit `ALLOWED_HOSTS`, trusted frontend and CSRF origins, and SMTP credentials in production.
- Serve uploaded signatures and documents through permission-checked API endpoints. Do not expose the `media/` directory through a public static or web-server mapping.
- Use HTTPS and preferably host the frontend and API on the same site so browser cookie restrictions do not block sign-in.
- Keep backups of private media and generated documents on private storage.
