# Synthetic imaging workspace

The authenticated imaging panel accepts a narrow synthetic DICOM Part 10 fixture
profile. It supports uncompressed grayscale single-frame Explicit VR Little
Endian images. The workspace limits uploaded originals to 80 KiB. It generates a
sanitized PNG preview and stores the encrypted original, fixture report metadata
and review history. Studies with unsupported structures fail closed.

The workspace preserves reported pixel spacing and burned-in annotation flags.
Review records keep the source digest and reviewer choices. Measurements and
de-identified pixel export remain disabled. The scoped export contains synthetic
metadata and review evidence.
