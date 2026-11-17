"""Deployment-side initialization: python -m app.bootstrap --email ... ."""

from __future__ import annotations

import argparse
import getpass
import json
import re
import sys

from sqlalchemy import Connection, create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from .security import hash_password, verify_password
from .settings import settings


def initialize(
    connection: Connection, *, email: str, password: str, org_slug: str, org_name: str,
    team_slug: str, team_name: str, display_name: str, platform_admin: bool = False,
) -> dict[str, object]:
    """Create the initial identities in the caller's transaction; reruns preserve credentials."""
    email = email.strip().lower()
    if not email or "@" not in email or any(char.isspace() for char in email):
        raise ValueError("a valid email is required")
    if len(password) < 8:
        raise ValueError("password must contain at least 8 characters")
    for slug in (org_slug, team_slug):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug):
            raise ValueError("slugs must contain 1-64 lowercase letters, digits or hyphens")
    if not all(value.strip() for value in (org_name, team_name, display_name)):
        raise ValueError("organization, team and display names must not be empty")

    connection.execute(text(
        "insert into control.organizations(slug,name) values (:slug,:name) "
        "on conflict (slug) do nothing"), {"slug": org_slug, "name": org_name.strip()})
    org_id = connection.execute(text(
        "select id from control.organizations where slug=:slug"), {"slug": org_slug}).scalar_one()
    connection.execute(text(
        "insert into control.teams(org_id,slug,name) values (:org,:slug,:name) "
        "on conflict (org_id,slug) do nothing"),
        {"org": org_id, "slug": team_slug, "name": team_name.strip()})
    team_id = connection.execute(text(
        "select id from control.teams where org_id=:org and slug=:slug"),
        {"org": org_id, "slug": team_slug}).scalar_one()

    connection.execute(text(
        "insert into control.users(email,password_hash,display_name) values (:email,:hash,:name) "
        "on conflict (lower(email)) do nothing"),
        {"email": email, "hash": hash_password(password), "name": display_name.strip()})
    user = connection.execute(text(
        "select id,password_hash,is_active,is_platform_admin from control.users "
        "where lower(email)=:email"), {"email": email}).one()
    if not user.is_active or not verify_password(password, user.password_hash):
        raise ValueError("existing account credentials do not match; no account was changed")

    connection.execute(text(
        "insert into control.team_memberships(team_id,user_id,role) values (:team,:user,'admin') "
        "on conflict (team_id,user_id) do nothing"), {"team": team_id, "user": user.id})
    membership = connection.execute(text(
        "select role,status from control.team_memberships where team_id=:team and user_id=:user"),
        {"team": team_id, "user": user.id}).one()
    if membership.role != "admin" or membership.status != "active":
        raise ValueError("existing membership is not an active administrator; no membership was changed")
    if platform_admin:
        connection.execute(text(
            "update control.users set is_platform_admin=true where id=:user"), {"user": user.id})

    incarnation = connection.execute(text(
        "select incarnation_id from control.cluster_meta where id")).scalar_one()
    return {
        "organization_id": str(org_id), "team_id": str(team_id), "user_id": str(user.id),
        "is_platform_admin": bool(platform_admin or user.is_platform_admin),
        "incarnation_id": str(incarnation),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Initialize an organization, team and administrator")
    parser.add_argument("--email", required=True)
    parser.add_argument("--org-slug", default="local")
    parser.add_argument("--org-name", default="Local organization")
    parser.add_argument("--team-slug", default="engineering")
    parser.add_argument("--team-name", default="Engineering")
    parser.add_argument("--display-name", default="Administrator")
    parser.add_argument("--platform-admin", action="store_true", help="explicitly grant cluster administration")
    parser.add_argument("--password-stdin", action="store_true", help="read a single password line from stdin")
    args = parser.parse_args(argv)
    password = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else getpass.getpass("Password: ")
    engine = create_engine(settings.database_url)
    try:
        with engine.begin() as connection:
            result = initialize(
                connection, email=args.email, password=password,
                org_slug=args.org_slug, org_name=args.org_name,
                team_slug=args.team_slug, team_name=args.team_name,
                display_name=args.display_name, platform_admin=args.platform_admin,
            )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except SQLAlchemyError as exc:
        print(f"Initialization failed ({type(exc).__name__}); check CONTROL_DATABASE_URL and migrations.",
              file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
