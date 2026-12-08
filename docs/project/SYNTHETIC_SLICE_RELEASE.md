# Synthetic insole slice release

**Version** v0.1.0 proposed · **Implementation verified** `c1bb048` · **Candidate** `feat/synthetic-insole-slice` · **Destination** public `thyagocoan/personal_health`

## Change and impact

Release the synthetic insole slice. The application runs locally on loopback and handles synthetic captures for import, replay, export, deletion and recovery. Hosted CI, if selected, uses generated fixtures. No service deployment, real-data import or transfer of recovery material is part of this change.

## Prechecks

- Confirm the repository owner, name and owner-approved public visibility before any push. Audit committed history, including author metadata and restricted paths, before publication.
- Capture the actual candidate commit and confirm a clean feature branch. Check committed paths and common credential formats. Keep app settings, data, exports, keys and backups outside source control.
- Use the [verified local delivery evidence](SYNTHETIC_SLICE_DELIVERY.md). For hosted publication, require workflow success on the candidate and the applicable branch protection and review requirements before merging.

## Rollout and backout

Publish to the owner-approved public repository, open a pull request, verify required checks on its head, and merge through the repository's policy. Create the proposed tag and release only for the verified, merged commit.

If verification fails, withhold the release and retain the feature branch and evidence. If a published change needs backout, revert the release change through the normal review process. Apply the [local recovery runbook](../security/RECOVERY.md) only for a separate runtime recovery, preserving the deletion ledger and head.

## Validation and approvals

The owner approved public publication at [thyagocoan/personal_health](https://github.com/thyagocoan/personal_health). GitHub workflow authorization is complete and `main` requires hosted checks. The [release pull request](https://github.com/thyagocoan/personal_health/pull/1) is the record for hosted CI and merge. Published versions are listed on the [releases page](https://github.com/thyagocoan/personal_health/releases).
