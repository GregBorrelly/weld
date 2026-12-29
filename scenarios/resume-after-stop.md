# A run that stops can always be resumed without losing work

A run is interrupted for any reason: the day's budget is reached mid-feature, the laptop sleeps, the process is killed,
or a gate is waiting for a person who has gone home.

1. `weld status` shows the run and the phase it is in.
2. `weld resume RUN-ID` carries on from that phase: a half-built feature is built again on the same branch, a passed
   feature is not built twice, a gate that was waiting asks again.
3. Nothing the agents committed is lost: it is on the run's branch in `.weld/worktrees/RUN-ID`.
4. The event log for the run shows the stop and the resume as separate events, with the reason for the stop.

Satisfied when no interruption, at any phase, requires a person to edit `.weld/` by hand.
