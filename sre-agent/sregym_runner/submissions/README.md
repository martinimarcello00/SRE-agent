# Hand-written submissions

Diagnoses submitted by the fake driver (`sregym_driver.py --submit-file`) in step 2 of the verification plan.
They test SREGym's submission path and judge, not the agent.

- One plain-text file per submission, in English, named `<problem>_<variant>.txt`
  (e.g. `network_policy_block_correct.txt` for the positive control, `..._wrong.txt` for the negative one).
- The file content is sent verbatim (leading and trailing whitespace stripped).
- The driver refuses a missing or empty file (exit code 3) before contacting the conductor.
