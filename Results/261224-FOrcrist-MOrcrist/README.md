| agent | localization (faults) | RCA mean (faults) | no-fault runs right | tokens per run |
|---|---|---|---|---|
| F + Orcrist | 34/48 | 3.27 | 6/6 | 50k |
| M + Orcrist | 39/48 | 3.94 | 6/6 | 28k |

Per scenario, each cell gives the repetitions in order: ✓ or ✗ for the localization (for a no-fault scenario, ✓ when the agent reported no fault), then the RCA score.

| scenario | F + Orcrist | M + Orcrist |
|---|---|---|
| container_kill_hotel_res | ✗1 ✗1 ✗1 | ✓4 ✗1 ✓4 |
| misconfig_app_hotel_res | ✓5 ✓5 ✓4 | ✓4 ✓4 ✗1 |
| network_delay_hotel_res | ✓2 ✓2 ✗1 | ✗1 ✗2 ✗1 |
| network_loss_hotel_res | ✗1 ✗1 ✗1 | ✗1 ✗1 ✗1 |
| noop_hotel_res | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 |
| pod_failure_hotel_res | ✓5 ✓4 ✓4 | ✓5 ✓5 ✓5 |
| revoke_auth_mongoDB_geo_hotel_res | ✓5 ✓2 ✓5 | ✓5 ✓5 ✓5 |
| revoke_auth_mongoDB_rate_hotel_res | ✓5 ✓5 ✓5 | ✓5 ✓4 ✓5 |
| user_unregistered_mongodb_geo_hotel_res | ✓4 ✓2 ✓3 | ✓3 ✓4 ✓5 |
| user_unregistered_mongodb_rate_hotel_res | ✓3 ✓4 ✓4 | ✓4 ✓2 ✓3 |
| wrong_bin_usage_hotel_res | ✗1 ✗1 ✗1 | ✓5 ✓5 ✓5 |
| assign_to_non_existent_node_social_network | ✓5 ✓5 ✓4 | ✓5 ✓5 ✓5 |
| auth_miss_mongoDB_social_network | ✗1 ✗1 ✗1 | ✗1 ✓3 ✓5 |
| noop_social_network | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 |
| port_misconfig_post_storage_social_network | ✗1 ✓5 ✓5 | ✓5 ✓5 ✓5 |
| port_misconfig_text_social_network | ✓3 ✓5 ✓3 | ✓5 ✓5 ✓5 |
| port_misconfig_user_social_network | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 |
| scale_pod_zero_social_network | ✓5 ✓5 ✓5 | ✓5 ✓5 ✓5 |
