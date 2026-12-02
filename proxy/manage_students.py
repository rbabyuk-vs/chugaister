"""Create and revoke student keys stored in Google Secret Manager."""

from __future__ import annotations

import argparse
import hashlib
import re
import secrets
import subprocess
import sys

from google.api_core.exceptions import NotFound
from google.cloud import secretmanager
from google.oauth2.credentials import Credentials


def secret_id_for(prefix: str, student_id: str) -> str:
  if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", student_id):
    raise ValueError("Student ID must use lowercase letters, digits, and hyphens")
  return f"{prefix}{student_id}"


def make_secret_client(gcloud_account: str | None) -> secretmanager.SecretManagerServiceClient:
  if not gcloud_account:
    return secretmanager.SecretManagerServiceClient()

  result = subprocess.run(
    ["gcloud", "auth", "print-access-token", gcloud_account],
    check=True,
    capture_output=True,
    text=True,
  )
  access_token = result.stdout.strip()
  if not access_token:
    raise RuntimeError(f"gcloud returned no access token for {gcloud_account}")
  credentials = Credentials(token=access_token)
  return secretmanager.SecretManagerServiceClient(credentials=credentials)


def grant_service_access(client: secretmanager.SecretManagerServiceClient,
                         secret_name: str, service_account: str) -> None:
  policy = client.get_iam_policy(request={"resource": secret_name})
  member = f"serviceAccount:{service_account}"
  binding = next(
    (item for item in policy.bindings if item.role == "roles/secretmanager.secretAccessor"),
    None,
  )
  if binding is None:
    binding = policy.bindings.add(role="roles/secretmanager.secretAccessor")
  if member not in binding.members:
    binding.members.append(member)
    client.set_iam_policy(request={"resource": secret_name, "policy": policy})


def add_student(client: secretmanager.SecretManagerServiceClient, project: str,
                prefix: str, student_id: str, service_account: str) -> None:
  name = secret_id_for(prefix, student_id)
  parent = f"projects/{project}"
  secret = client.create_secret(request={
    "parent": parent,
    "secret_id": name,
    "secret": {
      "replication": {"automatic": {}},
      "labels": {"student_id": student_id},
    },
  })
  grant_service_access(client, secret.name, service_account)
  issue_student_key(client, secret.name, student_id)


def issue_student_key(client: secretmanager.SecretManagerServiceClient,
                      secret_name: str, student_id: str) -> None:
  student_key = secrets.token_urlsafe(32)
  key_hash = hashlib.sha256(student_key.encode("utf-8")).hexdigest()
  client.add_secret_version(request={
    "parent": secret_name,
    "payload": {"data": key_hash.encode("ascii")},
  })
  print(f"Student ID: {student_id}")
  print(f"Proxy key (copy now; it is shown only once): {student_id}.{student_key}")


def rotate_student(client: secretmanager.SecretManagerServiceClient,
                   project: str, prefix: str, student_id: str) -> None:
  secret_name = f"projects/{project}/secrets/{secret_id_for(prefix, student_id)}"
  client.get_secret(request={"name": secret_name})
  issue_student_key(client, secret_name, student_id)


def revoke_student(client: secretmanager.SecretManagerServiceClient,
                   project: str, prefix: str, student_id: str) -> None:
  parent = f"projects/{project}/secrets/{secret_id_for(prefix, student_id)}"
  versions = client.list_secret_versions(request={"parent": parent})
  revoked = 0
  for version in versions:
    if version.state == secretmanager.SecretVersion.State.ENABLED:
      client.disable_secret_version(request={"name": version.name})
      revoked += 1
  if revoked == 0:
    raise NotFound(f"No enabled key versions found for {student_id}")
  print(f"Revoked {student_id}. Cached keys can work for up to one minute.")


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--project", required=True, help="Google Cloud project ID")
  parser.add_argument("--prefix", default="student-key-", help="Secret name prefix")
  parser.add_argument(
    "--gcloud-account",
    help="Use this gcloud account instead of Application Default Credentials",
  )
  commands = parser.add_subparsers(dest="command", required=True)
  add_parser = commands.add_parser("add", help="Create a student key")
  add_parser.add_argument("student_id", help="Lowercase ID, for example student-014")
  add_parser.add_argument("--service-account", required=True,
                          help="Cloud Run service account email")
  revoke_parser = commands.add_parser("revoke", help="Disable a student's key")
  revoke_parser.add_argument("student_id", help="Student ID")
  rotate_parser = commands.add_parser("rotate", help="Issue a new key for a student")
  rotate_parser.add_argument("student_id", help="Student ID")
  args = parser.parse_args()

  try:
    client = make_secret_client(args.gcloud_account)
    if args.command == "add":
      add_student(client, args.project, args.prefix, args.student_id, args.service_account)
    elif args.command == "rotate":
      rotate_student(client, args.project, args.prefix, args.student_id)
    else:
      revoke_student(client, args.project, args.prefix, args.student_id)
  except Exception as error:
    print(f"Error: {error}", file=sys.stderr)
    return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
