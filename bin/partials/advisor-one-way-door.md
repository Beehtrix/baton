Mark the stop as a one-way door by adding `"one_way_door": true` and `"one_way_door_reason": "<short reason>"` to the JSON object whenever acting would:
- delete or migrate user data,
- touch production or a release,
- change an accepted ADR's decision, or
- start new spending (a paid service or plan).
Omit `"one_way_door"` or set it to `false` otherwise.
