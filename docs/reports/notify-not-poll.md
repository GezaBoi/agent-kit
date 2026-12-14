# Notify instead of polling replay

Replay the [synthetic delivery](../../tests/fixtures/pr-watch/notify-not-poll.json)
with `python3 -m unittest discover -s tests -p test_notify_replay.py -q`.
The same timeline runs in Claude-only, Codex-only and mixed configurations.

| Metric per deliverable | Model polling | Durable callbacks |
| --- | ---: | ---: |
| Model wait and status calls | 9 | 0 |
| Model resumes | 14 | 5 |
| Model resumes per actionable change | 2.8 | 1.0 |
| Event-to-action p50 | 29 s | 29 s |
| Event-to-action p90 | 40 s | 40 s |

The timeline contains three PR changes, two urgent child updates and three
routine status messages. The baseline model asks for PR status every 60 seconds
and waits between checks. Each status result, wait result or incoming message
resumes the model. The callback replay runs the detached watch loop and durable
outbox with the same 60-second observation cadence. Routine updates stay on the
board. Urgent child updates are delivered immediately in both cases. Latency is
measured from the fixture timestamp to observation and uses nearest-rank
percentiles over the five actionable changes.

The simulated clock excludes GitHub and Paseo transport time, model startup and
response time. These results describe the replay. Installation and delivery are
also exercised against synthetic Claude and Codex session records in the CLI
tests.
