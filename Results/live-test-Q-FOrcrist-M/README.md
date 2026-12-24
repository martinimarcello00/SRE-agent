# Live test: Q, F and M on the same injections

The 18 test scenarios (11 Hotel Reservation, 7 Social Network), 3 repetitions each, run on 23-24/12/2026. Each repetition injects the fault at its own load level (10 to 160 requests/s) and the three agents investigate the same injection. The agents use gpt-5.4-mini (medium reasoning effort), the judge gpt-5.1 with the 1-5 rubric of `prompts/evaluation_prompt.py`. Code: SRE-agent 99ad56c, MCP server 2626a96.

- **Q** (`hypothesis-orcrist-p2-b7.json`): architecture Q, started by Orcrist's snapshot. Without an alarm the run ends with no fault and no LLM call.
- **F** (`react-tool-free-planning-orcrist-p2-b7.json`, `agent_id` F-Orcrist): F with `get_anomalies` among its tools, which no prompt of its flow named. It called it in one run, `port_misconfig_post_storage` r3, which is kept here and left out of the tables. Started 90 s after the injection.
- **M** (`react-baseline-b14.json`): the single ReAct agent, without the detector. Started 90 s after the injection.

A run counts only if Jaeger lost no span. One file per run and agent; `table.txt` lists every run with Orcrist's first suspect.

| agent | localization (faults) | RCA mean (faults) | no-fault runs right | tokens per run |
|---|---|---|---|---|
| Q | 44/47 | 3.72 | 5/6 | 62k |
| F | 29/46 | 3.07 | 6/6 | 47k |
| M | 38/47 | 3.23 | 6/6 | 28k |

Per scenario, each cell gives the repetitions in order: ✓ or ✗ for the localization (for a no-fault scenario, ✓ when the agent reported no fault), then the RCA score.

| scenario | Q | F | M |
|---|---|---|---|
| container_kill_hotel_res | ✓4 ✓3 ✓4 | ✗1 ✗1 ✗1 | ✓3 ✓4 ✗1 |
| misconfig_app_hotel_res | ✓3 ✓3 ✓4 | ✓5 ✓5 ✓4 | ✓3 ✓5 ✓3 |
| network_delay_hotel_res | ✓4 ✓4 ✗1 | ✗2 ✗1 ✗1 | ✗1 ✓4 ✓2 |
| network_loss_hotel_res | ✗1 ✓2 ✓2 | ✗1 ✗1 ✗1 | ✗1 ✓2 ✗1 |
| noop_hotel_res | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 |
| pod_failure_hotel_res | ✓5 ✓3 ✓5 | ✓4 ✓5 ✓5 | ✓5 ✓5 ✓4 |
| revoke_auth_mongoDB_geo_hotel_res | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 | ✓2 ✓5 ✓1 |
| revoke_auth_mongoDB_rate_hotel_res | ✓5 ✓4 ✓5 | ✓5 ✓4 ✓5 | ✓5 ✓4 ✗1 |
| user_unregistered_mongodb_geo_hotel_res | ✓4 ✓5 ✓5 | ✓4 ✓4 ✓4 | ✓3 ✓3 ✓3 |
| user_unregistered_mongodb_rate_hotel_res | ✓4 ✓5 ✓5 | ✓1 ✓3 ✓2 | ✓4 ✓4 ✓3 |
| wrong_bin_usage_hotel_res | ✓2 ✓2 ✓2 | ✗1 ✗1 ✗1 | ✗1 ✓5 ✓5 |
| assign_to_non_existent_node_social_network | ✓5 ✓3 ✓3 | ✓5 ✓5 ✓5 | ✓5 ✓3 ✗1 |
| auth_miss_mongoDB_social_network | ✓5 ✓5 ✓4 | ✗1 ✗1 ✗1 | ✓3 ✓3 ✗1 |
| noop_social_network | ✗1 ✓5 ✓5 | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 |
| port_misconfig_post_storage_social_network | ✓2 ✗1 ✓5 | ✗2 ✓4 | ✓5 ✓2 ✓2 |
| port_misconfig_text_social_network | ✓4 ✓3 ✓5 | ✓4 ✓2 ✗3 | ✓5 ✓5 ✓5 |
| port_misconfig_user_social_network | ✓3 ✓2 | ✓2 ✓5 | ✓3 ✗1 |
| scale_pod_zero_social_network | ✓4 ✓5 ✓5 | ✓5 ✓3 ✓5 | ✓5 ✓5 ✓5 |

- `auth_miss_mongoDB`: the runs of 24/12, after the Social TLS certificates were renewed (aiopslab-applications 1a8eac4). With the expired ones mongod did not start, which is not the fault of the ground truth; those runs are not here.
- `pod_failure`: judged again with the ground truth of 3649a3b, which describes the pause image put in the running container. The first score is in `evaluation_old_gt`.
- `port_misconfig_user`: r1 is missing, Jaeger lost spans at 160 requests/s in its 3 attempts.
