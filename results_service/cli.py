from __future__ import annotations

import argparse
import getpass
import secrets
import sqlite3

from .config import Settings
from .database import Database, utc_now
from .security import hash_opaque_token, hash_password


def _database() -> Database:
    settings = Settings.from_env()
    settings.initialize_directories()
    database = Database(settings.db_path)
    database.initialize()
    return database


def _password() -> str:
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise SystemExit("Passwords do not match")
    if len(first) < 10:
        raise SystemExit("Password must be at least 10 characters")
    return first


def _create_user(database: Database, username: str, role: str) -> None:
    username = username.strip()
    if not username or len(username) > 100:
        raise SystemExit("Username must be between 1 and 100 characters")
    password_hash = hash_password(_password())
    try:
        with database.connect() as connection:
            connection.execute(
                "INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                (username, password_hash, role, utc_now()),
            )
            connection.commit()
    except sqlite3.IntegrityError as exc:
        raise SystemExit("Username already exists") from exc
    print(f"Created {role} user {username}")


def _create_token(database: Database, name: str, scope: str) -> None:
    name = name.strip()
    if not name or len(name) > 100:
        raise SystemExit("Token name must be between 1 and 100 characters")
    raw = "rs_" + secrets.token_urlsafe(32)
    try:
        with database.connect() as connection:
            connection.execute(
                "INSERT INTO api_tokens(name, token_hash, scopes, created_at) VALUES (?, ?, ?, ?)",
                (name, hash_opaque_token(raw), scope, utc_now()),
            )
            connection.commit()
    except sqlite3.IntegrityError as exc:
        raise SystemExit("Token name already exists") from exc
    print("API token (shown once):")
    print(raw)


def _require_existing_user(database: Database, username: str) -> sqlite3.Row:
    with database.connect() as connection:
        user = connection.execute(
            "SELECT id, username, role, active FROM users WHERE username = ?", (username.strip(),)
        ).fetchone()
    if user is None:
        raise SystemExit("User does not exist")
    return user


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage the internal results service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create-admin").add_argument("username")
    commands.add_parser("create-user").add_argument("username")
    commands.add_parser("set-password").add_argument("username")
    commands.add_parser("enable-user").add_argument("username")
    commands.add_parser("disable-user").add_argument("username")
    token = commands.add_parser("create-token")
    token.add_argument("name")
    token.add_argument("--scope", choices=("publish", "read"), required=True)
    commands.add_parser("list-users")
    commands.add_parser("list-tokens")
    commands.add_parser("revoke-token").add_argument("name")
    arguments = parser.parse_args(argv)
    database = _database()
    if arguments.command == "create-admin":
        _create_user(database, arguments.username, "admin")
    elif arguments.command == "create-user":
        _create_user(database, arguments.username, "user")
    elif arguments.command == "create-token":
        _create_token(database, arguments.name, arguments.scope)
    elif arguments.command == "set-password":
        user = _require_existing_user(database, arguments.username)
        with database.connect() as connection:
            connection.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(_password()), user["id"]),
            )
            connection.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
            connection.commit()
        print(f"Updated password for {user['username']} and ended existing sessions")
    elif arguments.command in {"enable-user", "disable-user"}:
        user = _require_existing_user(database, arguments.username)
        active = 1 if arguments.command == "enable-user" else 0
        with database.connect() as connection:
            connection.execute("UPDATE users SET active = ? WHERE id = ?", (active, user["id"]))
            if not active:
                connection.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
            connection.commit()
        print(f"{'Enabled' if active else 'Disabled'} user {user['username']}")
    elif arguments.command == "list-users":
        with database.connect() as connection:
            users = connection.execute("SELECT username, role, active, created_at FROM users ORDER BY username").fetchall()
        for user in users:
            state = "active" if user["active"] else "disabled"
            print(f"{user['username']}\t{user['role']}\t{state}\t{user['created_at']}")
    elif arguments.command == "list-tokens":
        with database.connect() as connection:
            tokens = connection.execute(
                "SELECT name, scopes, created_at, last_used_at, revoked_at FROM api_tokens ORDER BY name"
            ).fetchall()
        for item in tokens:
            state = "revoked" if item["revoked_at"] else "active"
            print(
                f"{item['name']}\t{item['scopes']}\t{state}\t"
                f"created={item['created_at']}\tlast_used={item['last_used_at'] or '-'}"
            )
    elif arguments.command == "revoke-token":
        with database.connect() as connection:
            cursor = connection.execute(
                "UPDATE api_tokens SET revoked_at = ? WHERE name = ? AND revoked_at IS NULL",
                (utc_now(), arguments.name.strip()),
            )
            connection.commit()
        if cursor.rowcount != 1:
            raise SystemExit("Active token does not exist")
        print(f"Revoked token {arguments.name.strip()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
