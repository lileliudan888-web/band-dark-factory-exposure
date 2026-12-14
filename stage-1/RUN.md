# Run Stage 1

From this directory, build and start the service:

```sh
docker build -t exposure-stage-1 .
docker run --rm -e PORT=8080 -p 8080:8080 exposure-stage-1
```

The service stores its durable state at `/data/state.json` inside the container. Keep the
container's writable layer when restarting it, or mount a persistent directory at `/data`.
The API becomes ready at `GET /health`.
