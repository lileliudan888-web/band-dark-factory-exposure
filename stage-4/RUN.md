# Exposure Stage 4

This implementation includes advisory amendments and withdrawals, optional exploit timing, ordered exposure history, late scans, historical reads by day and knowledge cutoff, accepted-risk windows, and plans that do not install upgrades. It accepts native Stage 3 state exports through `POST /_test/import`.

From this directory, build and start the service:

```sh
docker build -t exposure-stage-4 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-4
```

The service stores durable state at `/data/state.json` inside the container. Keep the
container's writable layer when restarting it, or mount persistent storage at `/data`.
The API becomes ready at `GET /health`; the operations dashboard is at `/dashboard`.

The feed may amend an advisory at `POST /advisories/{id}/amendments` with `day`
and either `ranges`, `severity`, or both. It may withdraw an advisory at
`POST /advisories/{id}/withdrawal` with `day`. Both require an `Idempotency-Key`.
Advisory records include `amended_day` and `withdrawn_day`; historical exposure
and summary reads retain the severity and coverage in effect on the requested day.

The feed may report an exploit at `POST /advisories/{id}/exploited` with `day` and
optional `since`. `since` is the first exploited day and defaults to `day`; it must
be between advisory publication and the flag day. Historical exposure and summary
reads apply the exploit day and advisory severity effective for the requested day.
Same-day requests are applied in accepted order, so a close followed by a reopen
starts a new exposure on that day.

An operations caller may accept risk for an open exposure, or a team may accept risk
for its own deployment, at `POST /acceptances` with `deployment_id`, `advisory_id`,
`until`, and `day`. The acceptance covers `day` through `until`, inclusive. Exposure
records include the greatest covering `accepted_until`; accepted exposures are not
overdue and contribute no risk during that interval. Plans leave out exposures accepted
on the plan day.

A plan records recommended upgrades; it does not change installed packages. If a team
does not carry out an upgrade, the deployment continues to run its previously scanned
package set. A later scanner report changes installed state only when its reported package
set differs, so a missed upgrade does not create a fictitious scanner change.

To transfer a Stage 3 service, request its `GET /_test/export` document and POST that
document unchanged to `/_test/import` on this service. The import preserves the quarter,
ecosystems, dependency requirements, prior request history and completed idempotent
responses. A retry of a request completed before export returns its original status and
response bytes. The imported highest accepted day is the floor for later scans and `known`
historical reads. The same import endpoint also accepts the documented earlier-stage
snapshots.

State is written atomically to `/data/state.json`. The image uses only the Python standard
library at runtime and makes no network requests.
