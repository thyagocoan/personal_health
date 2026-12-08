# Synthetic insole slice release

**Version** v0.1.0 proposed · **Implementation verified** `c1bb048` · **Candidate** `feat/synthetic-insole-slice`

## Change and impact

Release the synthetic insole slice. The application runs locally on loopback and handles synthetic captures for import, replay, export, deletion and recovery. Hosted CI, if selected, uses generated fixtures. No service deployment, real-data import or transfer of recovery material is part of this change.

## Prechecks

- Confirm the repository owner, name and private visibility before any remote writes. A local-only release has no hosted CI result.
- Capture the actual candidate commit and confirm a clean feature branch. Check committed paths and common credential formats. Keep app settings, data, exports, keys and backups outside source control.
- Use the [verified local delivery evidence](SYNTHETIC_SLICE_DELIVERY.md). For hosted publication, require workflow success on the candidate and the applicable branch protection and review requirements before merging.

## Rollout and backout

For a hosted release, publish the candidate to the approved private repository, open a pull request, verify required checks on its head, and merge through the repository's policy. Create the proposed tag and release only for the verified, merged commit. For a local-only release, keep the candidate and tag in the local repository with the hosted checks explicitly recorded as unavailable.

If verification fails, withhold the release and retain the feature branch and evidence. If a published change needs backout, revert the release change through the normal review process. Apply the [local recovery runbook](../security/RECOVERY.md) only for a separate runtime recovery, preserving the deletion ledger and head.

## Validation and approvals

Check the final commit, tag, destination visibility and workflow status as applicable. The owner authorized proceeding with release preparation. The destination and any hosted account or permission changes remain to be confirmed. No release action has been performed.
