# Synthetic FHIR exchange

The owner selects exact saved revisions and verified lab observation IDs.
The export validates the repository's small FHIR R4 4.0.1 collection profile,
including its synthetic Patient, DiagnosticReport and Observation resources,
reviewed ImagingStudy references, and Provenance. Stable identifiers and
source anchors preserve lineage. The exporter refuses unreviewed observations,
superseded reports, changed revisions and uncertain imaging reviews.

The round-trip validator checks the local profile and reference graph. Recipient
implementation-guide validation and deployment are separate decisions. The
exchange carries synthetic metadata and approved fields. It omits source
document bytes and DICOM pixels.

FHIR references include [Bundle](https://hl7.org/fhir/R4/bundle.html),
[Observation](https://hl7.org/fhir/R4/observation.html),
[ImagingStudy](https://hl7.org/fhir/R4/imagingstudy.html), and
[Provenance](https://hl7.org/fhir/R4/provenance.html).
