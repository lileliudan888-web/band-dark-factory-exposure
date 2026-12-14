# Factory
Three seats in one BAND Desktop room: planner, builder, checker.
Flow: job brief -> planner emits staged plan with acceptance checks -> builder implements smallest passing slice, posts evidence (commands + outputs) -> checker independently re-runs checks, files defects or accepts -> repeat until all stages pass or budget ends. Human only supplies the job and accepts/rejects final handover.
Seats: planner owns decomposition; builder owns implementation; checker owns independent verification. Handoffs are @handle messages carrying the whole task, criteria, and evidence.
Costs/time/model spend: recorded at packaging from usage.json.
