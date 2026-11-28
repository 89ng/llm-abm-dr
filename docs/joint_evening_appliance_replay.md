# Appliance replay for the joint evening exercise

The replay supplies the same household presence, appliance stock, and ordinary appliance demand to all study arms. It covers 1–18 January 2025 on the study weather clock (UTC+01:00), from 1 January 00:00 through 18 January 22:00, exclusive. The event is 15 January 17:00–22:00. The fitted activity and occupancy models generate independent weekday realizations. The study does not interpret these days as observed schedules or model weekend effects.

## Reproduce the inputs

Use the isolated simulator environment with the existing fitted package and data in the local WSL workspace.

```bash
/home/zhang/llm_abm/outputs/appliance_match_review_2026-11-25/test-env/bin/python \
  scripts/prepare_joint_appliances.py \
  --source-root /home/zhang/llm_abm \
  --output-dir ../inputs
```

The producer takes the final corrected postcode study selection and excludes household IDs 345, 473, 785 and 947, whose household feature rows are unsupported by the fitted model. It verifies the selected source rows against the audited crosswalk and raw-file hashes. Stock and survey response come from the linked survey records. The fitted predictors supply missing counts, frequency or response values where applicable. “More than 2” is encoded as three for stock. Reported shared use establishes access to the associated service when the reported appliance count is zero. The shared survey answer controls meter assignment. An unspecified fixed slot for private laundry is treated as discretionary because the survey item is conditional on shared use.

Appliance occurrence, the original quarter-hour shapes, and the household occupancy transitions come from the existing fitted engine. The study uses master seed 42. The SHA-256 derivation separates household identity, simulated date and draw purpose. The study calendar and seed were fixed before examining cycle opportunities. A dryer program already started when the original engine encounters midnight continues on the next calendar day with the same fitted phases and power. The adapter records the original program and restores its remaining intervals without a new draw. Exported sleeping-at-home flags use the intersection of fitted hourly sleep and the finalized 15-minute occupancy. This resolves 61 at-home sleep labels at staggered occupancy transitions across the 16 baseline replays, with zero corrections during the event. Starts are screened using the same presence and sleep flags.

## Evidence and action rules

The voluntary arm uses one overall invitation draw per household and one acceptance draw per eligible group. The study maps explicit strong, intermediate and refusing responses to 1, 0.5 and 0 as in the fitted package's probability summaries. “Less than 1 hour” permits up to 45 minutes on the 15-minute grid. The few-hour response permits up to four hours and day-scale responses are capped at 24 hours. The policy conditionally enumerates permitted group subsets with positive acceptance support using the same first-feasible-slot rules. Fitted missing-response probabilities can give positive conditional support to delays that a resident might decline. This is a conditional coordination scenario. An action is performed with resident agreement and survey control labels do not confer remote authorization.

A candidate moves the whole recorded shape to the first feasible start on or after 22:00, subject to awake/present start, no use of the same modeled appliance at the new times, observed delay limits, and completion by the replay horizon. A washer and downstream dryer moved together count as one group and preserve the transfer interval. Once a washer begins it continues. Its dryer can be considered separately if the dryer is scheduled to start in the event. Shared and fixed laundry stay on their modeled baseline times because actual reservation and rebooking calendars are unavailable. The shared meter represents household-assigned shared service, with no cross-household reservation inference.

## Replay files

- **appliance_profiles.npz** contains `values[variant, time, channel]`, `variant_id`, ISO `timestamps` and `channels`. The first four channels are interval mean watts for household electricity, outside electricity, household sensible heat, and outside sensible heat credited to this thermal zone. The last two are 0/1 occupancy and sleeping-at-home. Combined electricity is the sum of the two meter channels.
- **appliance_options.csv** links each replay variant to its household, its role as baseline and/or the sampled voluntary result, observed household size, event group counts, and whole-cycle action metadata. The same baseline row also marks the sampled voluntary result when no action was accepted.
- **appliance_cycles.csv** records the baseline wet-appliance cycles, their meter, event-overlap energy and whether a cross-midnight tail was recovered.
- **appliance_decisions.csv** records group-level scheduling/participation outcomes and separate conditional coordination reasons.
- **appliance_sources.csv** records which stock, usage and DR assumptions came from the survey or fitted model.

The legacy 0.9 sensible fraction applies to other private electrical loads. The model assumes 0.5 for each private wet appliance to represent uncredited heat lost via discharge, exhaust or condensation. These fractions are common across all arms. Shared appliance electricity is reported outside the household meter and receives zero sensible heat credit within the dwelling. The exported household sensible heat already includes its end-use fractions.
