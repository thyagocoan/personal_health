# Synthetic laboratory reports

The owner workspace accepts marked synthetic report JSON. Each observation retains
the source timestamp, code, amount, unit and flag. The review identifier binds
confirmation to those fields and the report identity. Changes require a new review.

Trend series contain reviewed observations from current reports. An amendment
supersedes the original report, and revision chains with missing, conflicting or
cyclic references are rejected. Concentrations reported in `mg/L` are converted to
`g/L` for comparison while retaining the source unit. Other units form separate
series. The workspace uses session state and clears it on lock or reload.
