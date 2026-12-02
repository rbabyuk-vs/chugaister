# Alerts API proxy deployment

This service runs on Google Cloud Run. It checks each student's proxy key, then calls alerts.in.ua with the private class token. It stores no student data in a database.

## Routes

- `GET /healthz` returns service health.
- `GET /v1/alerts/active?oblast_uid=<uid>` returns active alerts for one oblast.
- `GET /v1/iot/active_air_raid_alerts/<uid>.json` returns one compact IoT status. The proxy calls the alerts.in.ua v2 endpoint.
- Send `Authorization: Bearer <student-id>.<student-key>` to both API routes.

The proxy writes a JSON activity record to Cloud Logging for every alert request. The record includes the student ID, route, time, result, and cache state. It does not include a key.

## Create secrets

Enable these APIs and create the Cloud Run service account first. Use Google Cloud credentials with permission to create secrets and add secret versions.

```sh
gcloud services enable run.googleapis.com secretmanager.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com
gcloud iam service-accounts create alerts-proxy
```

Create the upstream token secret. Enter the token when prompted; do not put it in a source file or shell command:

```sh
gcloud secrets create alerts-api-token --replication-policy=automatic
read -s ALERTS_TOKEN
printf '%s' "$ALERTS_TOKEN" | gcloud secrets versions add alerts-api-token --data-file=-
unset ALERTS_TOKEN
```

Install the admin tool's dependencies, then create one key per student. The command prints the full proxy key once. Give it to that student through a private channel.

```sh
python3 -m pip install -r proxy/requirements.txt
python3 proxy/manage_students.py --project YOUR_PROJECT_ID \
  --gcloud-account YOUR_GOOGLE_ACCOUNT add student-014 \
  --service-account alerts-proxy@YOUR_PROJECT_ID.iam.gserviceaccount.com
```

The service stores a SHA-256 hash of each student's key in a secret named `student-key-<student-id>`. To revoke a student's key:

```sh
python3 proxy/manage_students.py --project YOUR_PROJECT_ID \
  --gcloud-account YOUR_GOOGLE_ACCOUNT revoke student-014
```

To issue a replacement key, use `rotate`. The old key stops working after the one-minute in-memory key cache expires:

```sh
python3 proxy/manage_students.py --project YOUR_PROJECT_ID \
  --gcloud-account YOUR_GOOGLE_ACCOUNT rotate student-014
```

The new key may take up to one minute to work because each Cloud Run instance caches the current key hash.

The Python tool uses Application Default Credentials by default. Pass `--gcloud-account` to use an account already signed in with `gcloud` and leave your ADC file unchanged. For example, use `--gcloud-account bromister@gmail.com`.

## Deploy

Set `YOUR_PROJECT_ID` and `YOUR_REGION`, then run these commands from the repository root:

```sh
gcloud secrets add-iam-policy-binding alerts-api-token \
  --project YOUR_PROJECT_ID \
  --member=serviceAccount:alerts-proxy@YOUR_PROJECT_ID.iam.gserviceaccount.com \
  --role=roles/secretmanager.secretAccessor
gcloud run deploy alerts-proxy \
  --source proxy \
  --project YOUR_PROJECT_ID \
  --region YOUR_REGION \
  --service-account alerts-proxy@YOUR_PROJECT_ID.iam.gserviceaccount.com \
  --allow-unauthenticated \
  --min 0 \
  --max 1 \
  --concurrency 8 \
  --set-env-vars GCP_PROJECT_ID=YOUR_PROJECT_ID,STUDENT_SECRET_PREFIX=student-key-,CACHE_SECONDS=60,MAX_STALE_SECONDS=300,STUDENT_KEY_CACHE_SECONDS=60,STUDENT_REQUESTS_PER_MINUTE=30,UPSTREAM_REQUESTS_PER_MINUTE=8,STUDENT_UPSTREAM_REQUESTS_PER_MINUTE=4,FAILED_AUTH_PER_IP_PER_MINUTE=30 \
  --set-secrets ALERTS_API_TOKEN=alerts-api-token:1
```

The service must accept public HTTPS requests because student devices do not sign in to Google Cloud. Student keys protect the API route. The proxy uses one Cloud Run instance so its memory cache and upstream request limit are shared by all students. The service scales to zero when it has no traffic. Secret access is granted on each secret, rather than across the whole project.

The token secret is pinned to version `1` in this command. If you rotate the upstream token, add a new secret version and deploy a new revision with that version number.

## Call the proxy

```sh
curl -H 'Authorization: Bearer student-014.REPLACE_WITH_STUDENT_KEY' \
  'https://YOUR_CLOUD_RUN_URL/v1/alerts/active?oblast_uid=27'

curl -H 'Authorization: Bearer student-014.REPLACE_WITH_STUDENT_KEY' \
  https://YOUR_CLOUD_RUN_URL/v1/iot/active_air_raid_alerts/27.json
```

The service allows 30 calls per student per minute. It limits failed key checks to 30 per minute for each client IP. A valid key that is in the cache always works, also from a limited IP. The service makes no more than 8 upstream requests per minute, and one student can cause no more than 4 of them. When a student reaches that limit, the service returns cached data or `429`.

The proxy uses the last `X-Forwarded-For` entry as the client IP. Cloud Run adds this entry. A client cannot change it. It caches successful alert data for 60 seconds. If the upstream service fails or the upstream limit is reached, it can return cached data for up to five minutes. A replaced or revoked student key can remain active in a running instance for up to one minute.

Alert data can be delayed or unavailable. Do not use this service for safety-critical decisions.
