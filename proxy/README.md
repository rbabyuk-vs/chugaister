# Student API Guide

Use this API to get alert data for one region. Every request goes through the class proxy.

## Your key

Your teacher gives you one key. It looks like `surname.RANDOM_KEY`.

Send it in the `Authorization` header. Do not post your key in a public repository or chat.

```http
Authorization: Bearer surname.RANDOM_KEY
```

## Choose a region

Use the oblast UID in the full-alert endpoint. Use a location UID in the IoT endpoint. For Lviv Oblast, use `27` in both endpoints.

| UID | Region |
|---:|---|
| 3 | Khmelnytska Oblast |
| 4 | Vinnytska Oblast |
| 5 | Rivnenska Oblast |
| 8 | Volynska Oblast |
| 9 | Dnipropetrovska Oblast |
| 10 | Zhytomyrska Oblast |
| 11 | Zakarpatska Oblast |
| 12 | Zaporizka Oblast |
| 13 | Ivano-Frankivska Oblast |
| 14 | Kyivska Oblast |
| 15 | Kirovohradska Oblast |
| 16 | Luhanska Oblast |
| 17 | Mykolaivska Oblast |
| 18 | Odeska Oblast |
| 19 | Poltavska Oblast |
| 20 | Sumska Oblast |
| 21 | Ternopilska Oblast |
| 22 | Kharkivska Oblast |
| 23 | Khersonska Oblast |
| 24 | Cherkaska Oblast |
| 25 | Chernihivska Oblast |
| 26 | Chernivetska Oblast |
| 27 | Lvivska Oblast |
| 28 | Donetska Oblast |
| 29 | Autonomous Republic of Crimea |
| 30 | Sevastopol |
| 31 | Kyiv city |

These UIDs come from the [alerts.in.ua API region list](https://devs.alerts.in.ua/v3/).
The IoT endpoint also accepts UIDs for districts, communities, and cities. The table lists oblasts and cities with special status.

## Full alert data

Use `oblast_uid` to get alert records for one oblast. The response has an `alerts` array. It can be empty when there are no reported alerts for that oblast.

```sh
curl -H 'Authorization: Bearer surname.RANDOM_KEY' \
  'https://alerts-proxy-836933579817.europe-west1.run.app/v1/alerts/active?oblast_uid=27'
```

## Compact IoT status

Use the UID in the path. This endpoint returns one short status value as JSON.

```sh
curl -H 'Authorization: Bearer surname.RANDOM_KEY' \
  https://alerts-proxy-836933579817.europe-west1.run.app/v1/iot/active_air_raid_alerts/27.json
```

Status values:

- `R`: red alert is active.
- `Y`: yellow alert or warning is active.
- `P`: an alert is active in part of the region.
- `N`: no air-raid alert is reported.

The IoT route uses the alerts.in.ua v2 endpoint. See the [v2 IoT API docs](https://devs.alerts.in.ua/v3/) for the status format.

## Errors and limits

- `200`: the request worked.
- `400`: the region UID is missing or invalid.
- `401`: the key is missing or invalid.
- `429`: a request limit was reached. Wait, then try again. Too many requests for new regions also cause `429`.
- `502` or `503`: an upstream service or proxy error occurred.

The proxy allows 30 requests per student per minute. It caches each response for up to 60 seconds and limits requests to alerts.in.ua. Alert data can be delayed. Do not use it for safety-critical decisions.
