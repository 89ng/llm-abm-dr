"""Join qbuilding attributes from agents.json into hvac_flexibility_household_dataset.csv.

Matching key: hvac_flexibility household_id = agents.json id - 1
Output: hvac_flexibility_household_dataset_with_qbuilding_attributes.csv
"""

import json
import pandas as pd
import os

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
HVAC_CSV = os.path.join(PROJECT_ROOT, "hvac_flexibility_household_dataset.csv")
AGENTS_JSON = os.path.join(PROJECT_ROOT, "outputs", "agents.json")
OUTPUT_CSV = os.path.join(
    PROJECT_ROOT,
    "hvac_flexibility_household_dataset_with_qbuilding_attributes.csv",
)


def main():
    # Load hvac_flexibility
    hvac = pd.read_csv(HVAC_CSV)
    print(f"hvac_flexibility: {len(hvac)} rows, household_id range {hvac.household_id.min()}-{hvac.household_id.max()}")

    # Load agents.json
    with open(AGENTS_JSON, "r", encoding="utf-8") as f:
        agents = json.load(f)
    print(f"agents.json: {len(agents)} agents, id range {agents[0]['id']}-{agents[-1]['id']}")

    # Build qbuilding dataframe from agents.json
    # Matching: hvac household_id is 0-indexed row order (0..984)
    # agents.json id is 1-indexed with gaps (1..1027, 985 unique)
    # We verified earlier that row order matches perfectly (gender/age/postal_code)
    qb_records = []
    for i, a in enumerate(agents):
        household_id = i  # row-order matching: agents.json[i] <-> hvac row i
        qb = a.get("qbuilding", {})
        row = {"household_id": household_id}
        for k, v in qb.items():
            row[f"qb_{k}"] = v
        qb_records.append(row)

    qb_df = pd.DataFrame(qb_records)
    print(f"qbuilding dataframe: {len(qb_df)} rows, {len(qb_df.columns)} columns")

    # Verify matching
    hvac_ids = set(hvac["household_id"].unique())
    qb_ids = set(qb_df["household_id"].unique())
    missing = hvac_ids - qb_ids
    extra = qb_ids - hvac_ids
    print(f"\nMatching check:")
    print(f"  hvac IDs: {len(hvac_ids)}, qb IDs: {len(qb_ids)}")
    print(f"  Missing (in hvac but not qb): {len(missing)} -> {sorted(missing)[:10]}")
    print(f"  Extra (in qb but not hvac): {len(extra)} -> {sorted(extra)[:10]}")

    # Merge
    merged = hvac.merge(qb_df, on="household_id", how="left")

    # Check for unmatched rows
    unmatched = merged[merged["qb_egid"].isna()]
    print(f"\nUnmatched rows (qb_egid is NaN): {len(unmatched)}")
    if len(unmatched) > 0:
        print(f"  Unmatched household_ids: {sorted(unmatched['household_id'].tolist())[:20]}")

    # Save
    merged.to_csv(OUTPUT_CSV, index=False)
    print(f"\nSaved to: {OUTPUT_CSV}")
    print(f"Output: {len(merged)} rows, {len(merged.columns)} columns")

    # Summary of new columns
    new_cols = [c for c in merged.columns if c.startswith("qb_")]
    print(f"\nNew qbuilding columns ({len(new_cols)}):")
    for c in new_cols:
        non_null = merged[c].notna().sum()
        print(f"  {c}: {non_null}/{len(merged)} non-null")


if __name__ == "__main__":
    main()
