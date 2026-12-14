# Exposure Stage 2

From this directory, build and start the service:

```sh
docker build -t exposure-stage-2 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-2
```

The service stores durable state at `/data/state.json` inside the container. Keep the
container's writable layer when restarting it, or mount persistent storage at `/data`.
The API becomes ready at `GET /health`; the operations dashboard is at `/dashboard`.
