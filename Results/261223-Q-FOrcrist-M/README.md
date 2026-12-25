| agent | localization (faults) | RCA mean (faults) | no-fault runs right | tokens per run |
|---|---|---|---|---|
| Q | 45/48 | 3.71 | 5/6 | 62k |
| F | 30/47 | 3.11 | 6/6 | 48k |
| M | 39/48 | 3.21 | 6/6 | 28k |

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
| port_misconfig_user_social_network | ✓3 ✓3 ✓2 | ✓5 ✓2 ✓5 | ✓2 ✓3 ✗1 |
| scale_pod_zero_social_network | ✓4 ✓5 ✓5 | ✓5 ✓3 ✓5 | ✓5 ✓5 ✓5 |
