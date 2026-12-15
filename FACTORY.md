# Factory

## Seats and setup

This factory uses three Band seats. Stages 1-2 used GPT-6; Stage 3 onwards uses gpt-6.1-sol. The planner and checker use the Codex App Server harness; the builder uses Codex App Server as confirmed in the room. Their generic responsibilities are in `mandates/planner.md`, `mandates/builder.md`, and `mandates/checker.md`.

The seats share one Band room and one result repository. The planner turns each brief into ordered work with checks, the builder implements and commits one assigned stage, and the checker independently reviews the committed revision. A stage handoff includes the complete task and requirements so the receiving seat can start without searching earlier chat.

## Design choices

- Keep planning, implementation, and independent checking with separate seats. This makes ownership clear and lets review test the submitted revision without taking over its implementation.
- Keep the service in a self-contained stage folder. Each stage must carry its own build and run instructions.
- Resolve implementation choices from the supplied specification. Do not read hidden or later-stage checks to shape the service.
- Route review defects back to the builder with the request, expected result, observed result, and revision. The checker then repeats the reproduction against the new commit.

## Failure handling and current review

The checker found two malformed state-transfer documents that the initial service revisions accepted. The builder corrected import validation in revision `630e9c9eac896c6f4e500eae8a0340b20791bc00`. The checker re-ran both malformed-document cases from a clean clone: each returned `422` and left exported state unchanged. A valid rich export/import returned `204` and reproduced the same export. No further HTTP defect was reported.

The required Docker build and runtime-network isolation check remain unverified. Both builder and checker environments lack `/var/run/docker.sock`, so they cannot build or start the submitted image. The full session archive `room.json` also remains to be downloaded from Band Console before the repository is a complete submission package.

## Cost and time

The seats reported GPT-6. No token counts, model spend, or per-seat elapsed-time measurements were captured for this run; no numerical estimate is claimed here.
