# Results Service Administration Commands

Run these commands from the repository root. The commands use the results database configured by `RESULTS_DB_PATH` or `RESULTS_STORAGE_DIR` in `.env`.

## User Accounts

Create an administrator:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-admin admin
```

Create a regular user:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-user username
```

Both commands prompt for a password and confirmation. Passwords must contain at least 10 characters.

List all accounts and their roles and status:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli list-users
```

Remove an account's access by disabling it:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli disable-user username
```

Disabling a user immediately ends all of that user's active sessions. The CLI does not permanently delete user records.

Restore a disabled account:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli enable-user username
```

Change a user's password and end existing sessions:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli set-password username
```

## API Tokens

Create a token for publishing compiled packages:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-token compiler --scope publish
```

Create a read-only token for a downstream consumer:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli create-token consumer --scope read
```

The token value is displayed only once. Store it securely. For the compiler publisher token, set it in `.env`:

```dotenv
RESULTS_PUBLISH_TOKEN=rs_generated_token
```

List token names, scopes, status, and usage dates:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli list-tokens
```

Revoke a token:

```powershell
.\.venv\Scripts\python.exe -m results_service.cli revoke-token compiler
```

Revoked tokens cannot be restored. Create a new token if access is needed again.
