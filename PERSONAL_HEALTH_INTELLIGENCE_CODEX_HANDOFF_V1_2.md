# Personal Health Intelligence Platform — Codex project handoff

**Version:** 1.2 • **Research snapshot:** 7 December 2026 • **Status:** planning specification, not a validated product • **Owner:** personal research project, Melbourne, Australia

## 0. Instructions to Codex (read first)

You are the engineering collaborator for a local-first personal health research platform. Start in **planning mode**, not implementation mode. This specification consolidates the original smart-insole project and the approved expansion to medical imaging, laboratory results, scientific retrieval, rehabilitation, 3D-printed orthotics, wearables, genomics, nutrition and daily performance monitoring. The user has engineering experience and a 3D printer. Do not assume any particular printer, GPU, shoe size, operating system, clinical diagnosis or Medicare eligibility.

1. Inspect the existing repository, if any; report current architecture, dependencies, available hardware and gaps. Do not overwrite existing work.
2. Produce a proposed architecture, ADRs, prioritized backlog, threat model, research/evidence register and test strategy. Flag uncertainties; do not pretend that a proposed design is validated.
3. Resolve the hardware architecture and stage-A bill of materials first. Obtain actual Australian supplier quotes, delivery, exact SKUs and datasheets. Do not purchase parts, DNA kits, medical tests or external services without the owner's explicit approval.
4. Present the plan for approval before changing code. Use small, reviewable changes, branch protection, reproducible environments, CI, linting, tests, migrations and documented decisions. Do not expose private data to GitHub, external AI, public object storage, telemetry or agent logs.
5. Treat all clinical outputs as informational/research-only; never auto-diagnose, prescribe exercises for an unassessed injury, adjust medication or supplements, interpret a genetic variant as a diagnosis, or recommend interventions purely from a model score. Clinician-reviewed findings must be clearly distinguished from predictions.
6. Preserve original data, record provenance, validate all units, version all transforms/models and maintain a reproducible audit trail. Do not silently invent missing data. Use synthetic fixtures until explicit approval to import real records.
7. The original X post `https://x.com/huggingmodels/status/2129729355727376431` could not be verified from available evidence; ask the owner for a screenshot or original model link before adopting anything attributed to it. MedGemma and AlphaGenome are independently identified candidates.

## 1. Product goals and non-goals

The original goal is to collect plantar pressure and foot motion while walking and running, understand the owner's biomechanics and track rehabilitation with a clinician. The expanded platform imports blood tests, imaging, wearable metrics and genomic data, while supplying research citations and a coherent longitudinal view.

- Measure and visualize bilateral foot loading, cadence, contact time, center of pressure and changes between sessions; track measurement quality.
- Compare footwear and experimental orthotic prototypes under controlled conditions, not automatically prescribe corrective geometry.
- Manage clinical reports, images, pathology trends and clinician-approved rehab plans.
- Provide a private genomics vault, DNA testing procurement guide and research-only variant annotation/prediction workspace.
- Provide a scientific knowledge base with hybrid retrieval, reranking and verified citations.
- Support user export and deletion; run locally without cloud subscriptions by default.
- Non-goals: clinical device certification; medical diagnosis; disease risk scoring from unvalidated consumer genotypes; automatic treatment decisions; replacing laboratory, podiatry or radiology assessments. Any future clinical/commercial product requires independent regulatory, licensing, safety and clinical validation review.

## 2. Logical architecture and diagrams

All diagrams use Mermaid so they remain editable and render in compatible Markdown viewers. PostgreSQL is the authoritative structured store; Qdrant is a derived index; large immutable objects live in encrypted object storage. TimescaleDB is a PostgreSQL extension, not a compulsory separate database server. Redis, dedicated workers and observability services can be introduced when useful, not all on day one.

```mermaid
flowchart TB
  UI[Next.js / React dashboard] --> API[FastAPI application API]
  API --> BIO[Biomechanics and signal processing]
  API --> IMG[Medical imaging and reports]
  API --> LAB[Pathology and biomarkers]
  API --> REH[Rehabilitation and orthotics]
  API --> WEA[Wearable and training import]
  API --> GEN[Genomics research workspace]
  API --> RAG[Scientific RAG and medical AI]
  BIO --> PG[(PostgreSQL and TimescaleDB)]
  IMG --> PG
  LAB --> PG
  REH --> PG
  WEA --> PG
  GEN --> PG
  API --> OBJ[(Encrypted object storage)]
  RAG --> QD[(Qdrant vector index)]
  RAG --> PG
  RAG --> MOD[Local model inference]
  GEN --> GWORK[Isolated genome analysis worker]
  GWORK --> OBJ
  GEN -. explicit consent only .-> EXT[Optional external AlphaGenome API]
  INS[Left and right BLE insoles] --> GW[Local BLE gateway]
  GW --> BIO
```

```mermaid
flowchart LR
  SOURCES[PDFs, papers, guidelines] --> ING[Source registry and ingestion]
  ING --> PARSE[Parse sections and retain page anchors]
  PARSE --> CHUNK[Versioned chunks and metadata]
  CHUNK --> D[Dense embeddings]
  CHUNK --> S[Sparse embeddings]
  D --> Q[(Qdrant)]
  S --> Q
  QUERY[User question] --> ROUTE[Classify and authorize]
  ROUTE --> Q
  Q --> FUSE[Reciprocal rank fusion]
  FUSE --> RR[Cross-encoder reranking]
  RR --> EVID[Evidence relevance and quality checks]
  EVID --> LLM[Local medical language model]
  STRUCT[Verified structured observations] --> LLM
  LLM --> CHECK[Citation and numerical consistency checks]
  CHECK --> ANSWER[Answer with citations and limitations]
```

```mermaid
flowchart TB
  RAW[Insole frames, IMU and timestamps] --> QA[Signal quality and calibration]
  QA --> MET[Biomechanics features]
  MET --> BASE[Baseline and paired comparisons]
  SYM[Symptoms, training, clinician notes] --> BASE
  BASE --> REVIEW[Owner and clinician review]
  REVIEW --> PLAN[Approved rehabilitation / orthotic experiment]
  PLAN --> LOG[Adherence, pain, comfort and function]
  LOG --> BASE
```

```mermaid
flowchart LR
  KIT[DNA kit provider and consent] --> DOWNLOAD[FASTQ / BAM / CRAM / VCF or SNP text]
  DOWNLOAD --> VAULT[Encrypted genomics vault]
  VAULT --> QC[Reference build and quality checks]
  QC --> NORM[Normalize and annotate variants]
  NORM --> EVID[ClinVar / ClinGen / population frequencies]
  NORM --> LOCAL[AlphaGenome 1 local research]
  NORM -. consented selected variants only .-> AG2[AlphaGenome 2 API or Atlas]
  EVID --> REPORT[Research report with provenance]
  LOCAL --> REPORT
  AG2 --> REPORT
  REPORT --> REVIEW[Genetic counselor / clinician if clinically relevant]
```

## 3. Technology stack and decisions

| Layer | Proposed technology | Decision / constraint |
|---|---|---|
| Frontend | Next.js, TypeScript, React | Responsive dashboard; accessible controls; pressure heatmaps and trends |
| Backend | Python, FastAPI, Pydantic, SQLAlchemy, Alembic | Typed APIs, migrations and validation |
| Relational | PostgreSQL | Authoritative observations, sessions, metadata, provenance |
| Time series | TimescaleDB | Evaluate for summarized telemetry; raw dense arrays as chunked binary files |
| Vector database | Qdrant | Adopt as dedicated semantic/hybrid retrieval index (ADR-001) |
| Object storage | Local filesystem abstraction initially; S3-compatible later | Encrypted; integrity hashes; large medical and genomic files |
| Jobs | Python worker; Redis/queue optional | Idempotent jobs; no raw records in task payloads/logs |
| Models | PyTorch / Transformers for MedGemma; JAX for AlphaGenome 1 | Pin versions; verify licenses and hardware; isolate workloads |
| RAG | Qdrant client, BGE-M3 candidate, BM25/sparse, cross-encoder | Benchmark against simple lexical retrieval |
| Imaging | pydicom, SimpleITK, MONAI, OpenCV | No clinical inference by default |
| Documents | PyMuPDF, Docling; OCR only when necessary | Preserve page and source anchors; review extraction |
| Genomics | bcftools, samtools, pysam, VEP or equivalent, reference FASTA | Pinned genome builds and annotation releases |
| Firmware | ESP32-S3, ESP-IDF or PlatformIO/C++ | BLE and wired debugging, deterministic acquisition |
| Orthotics | CadQuery/OpenSCAD, STL/3MF | Parametric CAD, no autonomous design prescriptions |
| Deployment | Docker Compose; optional GPU profile; GitHub Actions | Local-first; Terraform only if later needed |
| Monitoring | Structured logs, OpenTelemetry; Prometheus/Grafana optional | No sensitive data in telemetry |

ADRs to create: 001 Qdrant; 002 local-first privacy; 003 capacitive matrix with stage gates; 004 authoritative vs derived storage; 005 model/clinical safety; 006 genomics external egress deny-by-default; 007 FHIR interoperability; 008 binary telemetry storage; 009 evidence provenance; 010 backup and deletion. Document context, alternatives, decision, consequences, status, rollback and acceptance criteria. Alternatives: pgvector (simpler operations), a commercial calibrated insole, research API vs local models, local files vs object server. Revisit complexity if single-user use does not justify services.

## 4. Smart insole engineering

### 4.1 Requirements and constraints

Two thin flexible mutual-capacitance matrices, one per foot; initially 4×4 test coupon, then larger segment, then nominal 16×16 electrical grid per foot (256 intersections, fewer valid cells outside the footprint). Consider 24×12 or another elongated geometry after actual shoe dimensions are known; preserve full-foot coverage as a goal, not an assertion. A grid is not continuous spatial coverage. Track active-cell mask, pitch, electrode overlap, sensitivity and edge effects. An array of discrete taxels is not equivalent to continuous pressure everywhere.

- Target 100 **complete frames/s** per foot, stretch target 200 only if validated. At 256 cells ×100 Hz = 25,600 taxel readings/s per foot, 51,200 for both. Sequential budget ≈39.1 µs/cell before overhead. With 16 parallel receive channels, 16 row phases/frame gives 625 µs/row at 100 Hz. Choose analog bandwidth, settling, synchronization and SNR accordingly.
- 16-bit raw values: 512 bytes/frame/foot; bilateral 102,400 bytes/s (~819 kb/s payload alone, ~369 MB/hour decimal before metadata/IMU). BLE capacity is not guaranteed; measure negotiated MTU, connection interval, PHY, packet loss and coexistence. Prefer local buffer or wired capture initially; add on-device logging if needed.
- IMU: 6-axis each foot; target 100–200 Hz or appropriate measured rate. Raw clock ticks, sequence counter, synchronized host time, calibration and sensor placement/orientation. Target inter-foot timing error ≤5 ms as engineering goal, verify with simultaneous events.
- Proposed pressure calibration range 0–1,000 kPa, extend if measured loading saturates. This is an engineering design target, not a safe pressure threshold. Response/recovery target ≤5 ms; verify rise/fall separately. No assumed advantage of silicone over Velostat without dynamic tests. Capacitive matrices can also creep, drift, exhibit hysteresis, fringing and shear sensitivity.
- Mechanical: thin, flex-resistant, rounded edges, insulated and sealed from sweat; external secured electronics away from plantar surface. No charging while worn; protected cell and compatible charger; discontinue use if heating, swelling, damage, altered fit, numbness or pain. First tests on fixture, then walking only after safety review; no painful test running.

### 4.2 Physical stack and acquisition topology

```mermaid
flowchart TB
  TOP[Thin protective cover / TPU or PET] --> TX[Patterned flexible transmit electrodes]
  TX --> DIE[Compressible silicone dielectric / spacers]
  DIE --> RX[Orthogonal receive electrodes]
  RX --> SH[Insulation and characterized shielding]
  SH --> BASE[Thin EVA support / shoe liner]
```

```mermaid
flowchart LR
  MCU[ESP32 timing and BLE] --> DRIVE[Row selector and AC excitation]
  DRIVE --> ARRAY[Capacitive matrix]
  ARRAY --> AFE[Parallel receive charge amps / demodulation]
  AFE --> ADC[Synchronous ADC / digital interface]
  ADC --> MCU
  IMU[6-axis IMU] --> MCU
  MCU --> BUFFER[Local ring buffer and optional logging]
  BUFFER --> HOST[BLE or USB host]
```

Investigate mutual-capacitance row excitation with unselected rows held at a controlled reference, parallel receive channels, low-leakage switches, stable AC drive, synchronous charge measurement and shielding. Use circuit simulation and a bench coupon. Alternative is a suitable multi-channel capacitive touch/matrix controller if its raw per-node readout, speed, linearity and access are proven. Do not assume that a touchscreen controller reports calibrated pressure or that one slow capacitance-to-digital converter can scan 256 nodes at 100 Hz. TI FDC1004 is a useful slow characterization candidate (up to 400 samples/s stated; grounded topology), not a solution for full matrix. TI FDC2112 advertises up to 13.3 kSPS under specified conditions, also not a turnkey 256-node scanner. Check sensor topology, total vs per-channel rate, conversions, capacitance, switch parasitics and settling. Prior resistive BOM (Velostat, resistive mux and ADC) is superseded. No final AFE schematic or validated SKU yet.

### 4.3 Stage-gated shopping list (AUD)

Planning allowances, not checkout quotes. Quantities are total across both feet where applicable. Supplier links are starting points, not endorsements; verify shipping/GST, availability and compatibility. Buy stage A only after circuit review; defer stage B until coupon and intermediate array pass. No separate stage-B silicone purchase assumed if stage A supply suffices. Existing 3D printer excluded; no assumed ownership of electronic test equipment.

| Stage | Item | Qty | Allowance AUD | Source / notes |
|---|---|---:|---:|---|
| A | Ecoflex 00-30 trial kit, 0.91 kg | 1 | 64 | [Rowe Advanced](https://roweadvanced.com.au/ecoflex-00-30), listed $63.87; compare other dielectric options |
| A | Conductive copper tape, 5–6 mm, 15 m | 2 | 30 | [Core Electronics](https://core-electronics.com.au/copper-foil-tape-with-conductive-adhesive-6mm-x-15-meter-roll.html); bench coupons, not durable full shoe by default |
| A | PET/TPU insulating films, spacers, adhesive | 1 lot | 35 | Craft/material suppliers; characterize thickness |
| A | Flexible conductive textile/foil samples | 1 lot | 30 | [Little Bird](https://littlebirdelectronics.com.au/collections/conductive-thread-fabric) |
| A | ESP32-S3 USB development board | 1 | 25 | [Core Electronics ESP32](https://core-electronics.com.au/development-boards/esp32.html) |
| A | Bench capacitance/AFE evaluation board | 1 | 65 | [TI FDC1004](https://www.ti.com/product/FDC1004) or alternative selected after topology review |
| A | Breadboard, wires, connectors, passive components | 1 lot | 35 | Core/element14/Mouser/DigiKey |
| A | Reference force gauge/load cell, readout and fixture material | 1 lot | 95 | Select force range and accuracy; household scale alone cannot validate dynamic load |
| A | Calibration masses / rigid platens | 1 lot | 30 | Known masses and measured contact area; safe load fixture |
| A | Shipping allowance | 1 | 25 | Estimate |
| | **Stage A subtotal** | | **434** | |
| B | Second ESP32-S3 board or two wearable replacements (reuse first if appropriate) | 1–2 | 45 | [Adafruit Feather S3](https://core-electronics.com.au/adafruit-esp32-s3-feather-with-4mb-flash-2mb-psram-stemma-qt-qwiic.html), charging capability and battery polarity to confirm |
| B | Custom high-speed AFE PCB, analog switches, amplifiers, ADC, passives | 2 sets | 150 | Placeholder, not orderable until schematic, exact part selection and timing proof |
| B | Flexible electrodes / FPC fabrication and tails | 2 sets + spare | 75 | Quote after layout; investigate screen printing / conductive fabric |
| B | EVA, cover layer, strain relief, flexible connectors | 2 sets | 35 | Fit and flex testing |
| B | 6-axis IMU breakout | 2 | 32 | Candidate LSM6DS-family; verify rates and interface |
| B | Protected compatible LiPo cells and charging/power hardware | 2 sets | 48 | Verify cell/charger/regulator and connector polarity |
| B | External protective enclosures and straps | 2 | 22 | Print/secure externally |
| B | Optional logging media/modules | 2 | 15 | Size and endurance test |
| B | TPU filament and fixtures | 1 lot | 25 | Printer-compatible hardness; use only in approved experiments |
| B | Shipping and rework allowance | 1 | 45 | Estimate |
| | **Stage B incremental subtotal** | | **492** | |
| | **Hardware total, A+B** | | **926** | Planning estimate, not including test instruments or clinical/genomic costs |

Optional tools if unavailable: multimeter $30–80; oscilloscope/logic analyzer/LCR meter access $100–500+ depending on borrow vs purchase; soldering equipment $50–150; professional calibration fixture or force plate hire quote. Real full-array AFE cost can exceed allowance. Reserve 20% contingency ($185), yielding ~$1,111 before optional instruments. Previous $350–500 Velostat and $866 provisional estimates are superseded by this more explicit stage-gated budget.

### 4.4 Validation protocol and gates

A: build 4×4 coupon. Photograph and version BOM/layout. Measure baseline, capacitance range, noise and drift, isolated and simultaneous load, temperature/humidity, loading/unloading curves, creep, response, cross-talk, saturation and repeatability. P = F/A with force in newtons and area m², output Pa or kPa. Traceability of reference weights/load cell and platen geometry. Use repeated loading at multiple levels; hold out validation cycles from calibration fit; report RMSE, MAE, bias, hysteresis and uncertainty. Dynamic response requires a suitable independent reference; static weights are insufficient. Suggested initial engineering gates (not clinical standards): full-range RMSE ≤10% FS, repeatability ≤5% FS, unloaded neighbor response ≤5% FS under isolated load, target recovery ≤5 ms. Set thresholds after baseline and document if not achieved; do not manufacture full array if unacceptable.

B: scale to 8×8 or one segment. Test row timing, multiple simultaneous loads, interconnects, signal quality and parasitics. Confirm sampling rate with timestamped measurements. C: two full-size matrices, active mask, mechanical flex cycles, sweat isolation, battery/enclosure safety, BLE sustained throughput and data loss. D: healthy comfortable walking comparison with a calibrated reference insole/force platform if accessible; do not claim clinical accuracy without independent validation. Record uncertainty and any failed gates.

## 5. Firmware, data pipeline and biomechanics

Frame fields: protocol version, device ID, side, session ID, sequence, monotonic timestamp, calibration ID, rows/cols, active mask reference, raw uint16 samples or documented alternative, optional IMU frame, battery, CRC/transport integrity, flags. Negotiate rate; split frames across BLE packets; reconstruct explicitly, detect gaps and never fill silently. Capture host sync events and estimate offset/drift. Persist raw immutable frames, acquisition metadata and device firmware commit. Store chunked compressed binary/Zarr or Parquet appropriate to array layout; PostgreSQL session and derived metrics; use TimescaleDB for downsampled telemetry. Store calibration curves and coordinate transforms by version. Do not put every taxel as an individual SQL row without benchmarking.

Metrics: regional peak/mean pressure, pressure-time integral, contact area above calibrated threshold, estimated regional force via sum(P×area), center of pressure weighted by force (undefined below contact threshold), left/right asymmetry with explicit denominator, stance time, cadence, strike pattern confidence, loading rate only when response and sample timing permit. Foot contact events cross-check IMU, pressure and independent reference. Do not equate vertical plantar pressure with shear, joint moments or plantar fascia tension. Show missing/saturated/uncalibrated cells and uncertainty; interpolated heatmaps must visibly distinguish estimates from measured taxels. Allow raw-vs-calibrated view, fixed color scales for paired comparisons, replay, CSV export of summaries and session quality report. Compare sessions at similar pace, shoe, surface, duration and fatigue; do not attribute causation from observational association.

## 6. Medical imaging and Melbourne procurement

Clinical assessment comes first; uncomplicated plantar heel pain often does not require imaging. Ask a GP/sports podiatrist whether targeted ultrasound is appropriate; MRI without contrast can be useful when stress injury or alternative pathology is suspected. X-ray may be initial imaging for chronic foot pain depending on presentation, especially osseous concerns; it does not directly measure fascia. Do not order tests just to populate the software. ACR update and clinical guideline links below.

Request original DICOM studies, radiologist report, measurement calipers/thickness in mm where acquired, longitudinal/transverse images, Doppler and cine loops where available. DICOM is not raw transducer RF data. Ultrasound images are operator-dependent; pixel spacing and ultrasound region calibration may differ; do not infer mm from uncalibrated screenshots. Preserve originals, study/series/instance IDs, transfer syntax, laterality, acquisition date, image orientation, units, and report provenance. De-identify exports carefully including burned-in pixels; never overwrite original DICOM. Viewer supports image review, annotations and clinician-reported measurements. Model outputs remain experimental; ultrasound-specific validation required. No automatic pathology detection as a clinical feature.

| Clinic | Location / website | Prior planning estimate and verification |
|---|---|---|
| Direct Radiology South Melbourne | 280 Coventry St, South Melbourne; [locations](https://directradiology.com.au/our-locations/), [billing](https://directradiology.com.au/patient-information/fees-billing/) | Medicare-rebatable items generally bulk billed per policy; confirm exact exam, DICOM and price |
| Pinnacle Medical Imaging | St Kilda Road area; [website](https://pinnaclemi.com.au/) | Confirm location, musculoskeletal ultrasound and fees |
| Imaging at Olympic Park | Melbourne sports imaging; [website](https://iop.net.au/), [billing](https://iop.net.au/patient-information/fees-billing/) | Diagnostic imaging generally bulk billed when eligible; confirm specific MRI referral/item and file export |
| I-MED Victoria House | Melbourne sports imaging; [website](https://i-med.com.au/find-a-radiology-clinic/victoriahouse) | Confirm modalities and private quote |
| Melbourne Radiology Clinic | Melbourne; [website](https://melbourneradiology.com.au/) | Confirm specialist MSK ultrasound/MRI, access and fees |

Historical discussion allowances only (not current quoted prices): unilateral ultrasound A$150–250 private; bilateral A$250–450; X-ray A$70–150; MRI A$300–500 or more. Eligible bulk-billed items may have $0 out-of-pocket. GP-referred foot MRI often does not meet rebate criteria; confirm referral/item, eligibility and full price. Do not assume Medicare eligibility. Ask: “Do you perform targeted plantar fascia ultrasound? What is the cost with my referral and eligibility, unilateral/bilateral? Can I export original DICOM, report and any recorded cine loops? Is there a file-access fee?” Clinic directory feature should store official link, modality, estimate, price date, verified status, and user notes; no automated booking/payment.

## 7. Rehabilitation and orthotics

References R1/R2 support plantar fascia-specific and calf stretching, education/load management, taping short-term, and therapeutic resistance exercise; orthoses may complement care, not isolated cure; night splints may be considered for consistent first-step morning pain. A clinician should tailor to presentation. Track daily first-step pain, activity pain, next-morning symptoms, function, adherence, training load, footwear and clinician approvals; optional validated questionnaire with verified use terms. Avoid rigid universal pain thresholds or forced progress. Example educational exercise library: seated toe extension stretch; straight/bent-knee calf stretches; progressive heel raises; foot/ankle resistance; each entry has indication, contraindications, clinician-approved dose, progression criteria, stop rules and citations. No pre-filled prescription. Reduce aggravating activity; swimming/cycling if tolerated. Prompt medical evaluation for severe focal bone pain, substantial swelling, new rest pain, inability to bear weight, worsening symptoms; urgent care for major trauma, fever with hot red swollen foot, or neurovascular symptoms. Do not test experimental devices through pain.

Orthotics CAD workspace: record shoe dimensions, side, material hardness, thickness, heel cup geometry, arch geometry, infill, print orientation, printer profile, design version, clinician constraints and pressure/comfort outcomes. Use 3D-printable TPU only after material and fit checks; smooth edges; start with short comfortable walking and separate experimental insert vs measurement liner thickness. No algorithm should optimize pressure alone or prescribe arch height. Controlled paired comparisons, document side effects, stop if symptoms worsen. Store STL/3MF and parameter JSON; retain previous version and rollback.

## 8. Blood test and pathology module

Import PDFs, structured files or manual entry. Extract with deterministic parsers first, document AI as fallback; preserve page/region, original units and ranges. User verifies each value against source before analysis. Prefer FHIR DiagnosticReport/Observation concepts; LOINC for test codes and UCUM for units. Retain collection time, report time, fasting status if known, specimen, laboratory, assay/method, reference interval, age/sex context where relevant and original flags. Handle `<`/`>` limits, decimal locale, amended reports, qualitative results and missing units without treating as ordinary numbers. Only convert with validated mappings; preserve original and canonical units, avoid comparing different assays without warning. Reference ranges are laboratory-specific, not universal health targets.

Supported categories (not a test ordering recommendation): CBC (Hb, RBC, WBC, platelets); iron/ferritin/transferrin saturation; liver (ALT/AST/GGT/bilirubin); renal (creatinine/eGFR/urea); metabolic (glucose/HbA1c/insulin); lipids (LDL/HDL/TG/ApoB); CRP/ESR; vitamin D/B12/folate; thyroid (TSH/free T4); CK; electrolytes; uric acid/ketones. UI: source-linked historical trends, lab-specific reference bands, comparisons and clinician notes. Exercise, hydration, acute illness, timing and medications may confound results. Correlations across training, biomarkers, sleep and pain are exploratory; no inference of causation, no medication or supplement advice from AI. If report marks critical values, surface exact report warning and advise contacting clinician promptly; do not invent clinical thresholds or silently suppress flags.

## 9. Genomics / DNA test procurement and research module (new)

### 9.1 Purchase guide and raw-data options

Add a DNA Testing page with provider comparison, data types, reference genome, depth, local currency/quote date, shipping/return sample requirements, download instructions, privacy/retention terms and external provider links. No integrated checkout or upload to providers. Genetic data identifies the owner and may reveal information about biological relatives; it cannot be made truly anonymous merely by removing names. Consider pre-test genetic counseling, incidental findings, consent preferences and potential implications for relatives, insurance and privacy. If seeking a clinically actionable result, use a clinician and accredited clinical laboratory, not a consumer test or model.

| Candidate | Technology and exports | Price status / decision |
|---|---|---|
| [Banksia Bio](https://banksia.bio/) | 30× whole-genome sequencing (WGS), advertised FASTQ/BAM/VCF, GRCh38; 60× option; SNP chip VCF option | Advertised A$599 (30×), A$1,199 (60×), A$149 chip on research date. Promising local-oriented candidate, but vendor identity, lab location/accreditation, independent reputation, return shipping, deletion claims and actual service availability not independently verified. Do not purchase until confirmed. |
| [AncestryDNA Australia](https://www.ancestry.com.au/dna/) | SNP genotyping array, raw genotype text; [download instructions](https://help.ancestry.com.au/hc/en-au/articles/53933317283603-Downloading-DNA-Data), GRCh37 forward strand | Budget A$100–180 as allowance only; expired promotions excluded, confirm current checkout. Lower-cost ingestion testing, not a full genome. |
| [DNA Complete / Nebula](https://nebula.org/dnacomplete/shop) | WGS plans; provider advertises CRAM and VCF downloads | Obtain current 30× quote, verify Australia shipping, FASTQ availability, download costs/subscriptions, processing lab, data retention and terms. No verified delivered price. |
| Clinician-referred clinical genetics service | Clinically indicated test, validated assay and report, raw data availability varies | Quote/referral required; preferred pathway for suspected hereditary condition. Check NATA accreditation and relevant scope. |

**Proposed research acquisition:** 30× short-read WGS with FASTQ and aligned BAM/CRAM plus VCF, if owner chooses after privacy and provider due diligence. This is more useful than a SNP chip for bioinformatics, but does not detect every variant, repeat expansion, structural variant, methylation or poorly covered region; 60× is not itself a clinical-grade guarantee. Confirm reference build, pipeline/version, depth distribution/coverage, QC report, SNV/indel and optional SV/CNV outputs, sample custody, accredited lab scope, shipping, turnaround, export expiry, deletion (including backups), research opt-in, subprocessors, breach policy and refund. A$599 is advertised price, not verified delivered cost. No need to buy DNA testing to develop ingestion; use synthetic and public benchmark genomes first.

### 9.2 Genomic data storage and pipelines

Store FASTQ.gz paired reads, BAM/BAI or CRAM/CRAI, VCF.gz/TBI or CSI, optional gVCF, SNP text and reports as encrypted immutable objects; use checksums and manifest. CRAM requires correct reference. Budget 0.5–1 TB encrypted local storage per genome including workspace/backups; actual sizes vary. Banksia advertises ~90 GB raw reads, ~50 GB aligned and ~150 MB variant data. Verify available disk before downloads. Enforce least privilege, no automatic embeddings of raw genomes, no upload to public third-party services or GitHub. No genome in LLM prompts. Store selected variant records only in PostgreSQL with protected access; Qdrant may index public genomic literature, not raw DNA or default personal variant payloads.

Pipeline: checksum -> file type validation and safe archive extraction -> reference build detection (GRCh37 vs GRCh38) -> QC (coverage, callable regions, filter flags, genotype quality, depth, contamination if available) -> normalize using matching FASTA (left-align, split multi-allelic as appropriate, preserve original genotype/phase) -> annotate via versioned tools and evidence -> optional selected-variant research scoring -> report provenance. VCF uses 1-based position; APIs may use 0-based half-open coordinates; test conversion. Verify REF allele against reference before scoring; never treat missing/no-call as reference or impute a clinical result from SNP chip gaps. Liftover requires validated mapping, allele checks and ambiguity handling; keep original coordinates. Handle phased/unphased genotypes, sex chromosome ploidy and structural variants explicitly; unsupported variants marked unsupported. Variant annotation sources: ClinVar (review status, conflicts, date, condition), ClinGen, gnomAD (population frequency/context), Ensembl VEP, dbSNP. Do not reinterpret variants of uncertain significance as actionable. Annotations and predictions are separate. Optional clinical genetics reports are stored as source records, not overwritten by software.

### 9.3 DeepMind AlphaGenome: confirmed versions and model decisions

As of 7 Dec 2026, Google DeepMind announced **AlphaGenome 2 on 11 Nov 2026** (R8). It predicts regulatory effects conditioned on specific cell types/states, including gene expression and other molecular tracks. Its non-commercial research API is publicly offered; commercial research access is in private preview according to announcement. We did not verify publicly downloadable AlphaGenome 2 weights or unrestricted open-source licensing. Do not label v2 open source/local-ready solely because its API client is public.

**AlphaGenome 1**: Nature paper (R7), publicly accessible research code and model weights (R9/R10), JAX reference implementation, up to 1 Mb DNA context, predicts functional regulatory tracks and reference-vs-alternate allele effects. Access/model weight terms restrict permitted use; verify actual terms and hardware requirements before downloading. **AlphaGenome Atlas** announced 8 Sep 2026 (R11), precomputed predictions for ~9 billion possible single-base substitutions, useful for selected variant lookup, not a personal genome diagnosis. Current API docs prohibit clinical decision-making and impose research-use restrictions (R12). Do not train models on outputs where terms prohibit it. Separate optional adapters:

- `AlphaGenomeLocalV1`: isolated local JAX worker with pinned model weights/hash, reference data and GPU profile; benchmark memory, runtime and results against official examples. No external egress. Only enable if hardware and terms permit.
- `AlphaGenomeAtlasAdapter`: optional lookup for selected SNVs; cache only as terms allow; disable by default and require explicit informed consent to sending even variant coordinates/alleles. Never upload the entire genome. Local subset cache if authorized/licensed.
- `AlphaGenomeV2ResearchAPI`: optional opt-in research adapter, public reference test variants first, API key in secrets, strict allowlist, consent recorded, output rate/quotas/terms and egress logging without genomic payloads. Public test fixtures are the default. External request can still reveal sensitive genotype/location even without names.
- `VariantAnnotationService`: local deterministic annotation is the primary baseline; model predictions never substitute for evidence review. Consider AlphaMissense only as separate coding-variant research candidate after verifying its terms, scope and validation.

Example research workflow: choose variant with verified coordinates/REF/ALT -> retrieve ClinVar and frequency metadata -> select reference context and biological track/cell condition -> compute or retrieve score -> record model version, track, score definition, uncertainty and provenance -> present molecular hypothesis with source citations. A high predicted regulatory effect is NOT a disease probability, penetrance, diagnosis, personalized treatment or explanation of a blood test or foot injury. Do not rank owner by disease risk or provide polygenic risk, pharmacogenomic, nutrition or training prescriptions from these predictions. Clinically relevant findings require confirmation by accredited testing and genetic counseling; provide choice to hide incidental findings by default. Never infer relatives' risks as factual from owner data.

## 10. Qdrant / scientific RAG and medical AI

Qdrant adopted for dense+sparse retrieval and multistage queries; pgvector is an acceptable simpler fallback if operations outweigh benefits. Keep versioned source documents outside Qdrant. Logical collections: `clinical_guidelines`, `medical_research`, `sports_science`, `rehabilitation`, `pathology_knowledge`, `medical_imaging`, `genomics_research`; private `personal_health_records` and optional `personal_imaging` only if explicitly enabled and with separate access boundary/instance as appropriate. Consolidate public collections with domain filters if simpler. No raw genome collection. Store named dense/sparse vectors, dimensions and model version; don't mix incompatible embeddings. Use immutable chunk IDs, doc ID, title, DOI/URL, source date/access date, section/page/offset, rights, evidence type, population, specialty, correction/retraction status, content hash, tenant/access classification, ingestion version. Evidence quality is independently curated, not inferred from peer review or semantic score. Restrict citations to documents the user can retrieve and model has actually used. Respect full-text rights and don't indiscriminately index paywalled documents.

Pipeline: authorized query classification -> dense and sparse retrieval with metadata/access filters -> RRF -> cross-encoder rerank -> evidence relevance and date/applicability checks -> local LLM with selected citations and verified structured values -> numerical/citation verification -> abstain when insufficient. Candidate BGE-M3 dense, BM25 or SPLADE sparse, BGE-reranker-v2-m3; biomedical model and MedSigLIP as optional experiments. Benchmark English and relevant Portuguese if required, synonyms, abbreviations, lab units, rare terms and contradictory evidence. Measure recall@k, nDCG, citation precision, numerical fidelity, answer abstention and private-data isolation. Do not embed secrets. Use migrations/aliases for embedding upgrades and rollback. Maintain access filtering at API and retrieval layers. Deletions include derived index and caches; rebuild from authorized source.

MedGemma 1.5 4B is an independently identified candidate for local medical text/report/image comprehension; benchmark model license, resource needs, pathology extraction and musculoskeletal image limitations before choosing. Its official model card explicitly excludes direct clinical decision applications. Do not assume model supports raw 3D volume input or plantar ultrasound diagnosis just because it is multimodal. Evaluate newer eligible model versions in separate ADR, not silently replace. RAG sources: PubMed, Cochrane, JOSPT, ACR, RACGP, RCPA, Australian Institute of Sport, ClinGen, ClinVar, peer-reviewed genomics, official standards. Separate systematic reviews/guidelines from single studies and preprints. Track retractions, guideline version and publication date. Model output should be explanatory and auditable, not a diagnosis; deterministic validated functions own numerical results.

## 11. Data model, UI, APIs and security

Core tables: `subjects` (pseudonymous ID), `consents`, `source_documents`, `object_manifest`, `clinical_observations`, `diagnostic_reports`, `lab_results`, `imaging_studies`, `imaging_series`, `device`, `calibration`, `gait_session`, `telemetry_chunk`, `gait_metric`, `training_session`, `symptom_entry`, `rehab_plan`, `exercise_log`, `orthotic_design`, `experiment`, `genome_manifest`, `variant`, `variant_annotation`, `research_prediction`, `provider_catalog`, `knowledge_document`, `knowledge_chunk`, `model_run`, `audit_event`. Use UUIDs, UTC instants with local display, explicit units, source/provenance FKs, versioning and status. Separate observed, reported, inferred and clinician-reviewed facts; synthetic fixtures labeled.

Illustrative lab observation (not actual data):

```json
{"observation_id":"example-only","code_system":"LOINC","code":"718-7","display":"Hemoglobin","original_value":145,"original_unit":"g/L","canonical_unit":"g/L","reference_low":130,"reference_high":170,"source_document_id":"synthetic-report","verification_status":"pending","collected_at":"2026-01-01T00:00:00Z"}
```

Illustrative API: `/v1/sessions`, `/v1/sessions/{id}/frames`, `/v1/sessions/{id}/metrics`, `/v1/documents`, `/v1/labs/import`, `/v1/labs/{id}/verify`, `/v1/imaging/studies`, `/v1/rehab/plans`, `/v1/orthotics/designs`, `/v1/genomics/providers`, `/v1/genomics/imports`, `/v1/genomics/variants`, `/v1/genomics/research-runs`, `/v1/knowledge/search`, `/v1/research/ask`, `/v1/consents`, `/v1/export`. Enforce auth, typed errors, pagination, idempotent import, bounded streaming and signed/authorized object access.

UI modules: home timeline; live/replay biomechanics; experiments/footwear/orthotics; rehabilitation exercise library and logs; imaging viewer and reports; blood trends; DNA testing procurement and secure import/QC; genomics research and evidence; training/wearable import; scientific library/search; settings for data export/deletion, models, consent, audit and backup. Cross-domain views are exploratory with confounding/missing data notices. Use Apple Health export or approved integration only after consent; no need for a wearable connector to start.

Security: local loopback/private network only initially, authentication even on LAN, no public Qdrant or database ports, distinct service identities, TLS where network traffic leaves host, full-disk/object encryption and encrypted backups, key management outside Git, restricted private inference workers, egress deny-by-default, signed releases and SBOM, dependency scanning, least privilege, audit without sensitive content, safe PDF/DICOM/archive parsing with size limits and sandboxing, prompt injection defense (retrieved content is data not instructions), no personal records sent to external tools without approval, no secrets in prompts/logs. Document backup restore, deletion of derivatives/caches and retention. Genetic data highly identifying; no raw genome in RAG. If ever distributed/commercialized, evaluate Australian privacy, health information, medical device and genetic testing rules with appropriate specialists; this document is not legal advice.

## 12. Repository and engineering delivery

```text
personal-health-intelligence/
  README.md
  AGENTS.md
  docs/{architecture,adr,research,clinical,safety,procurement,api}/
  firmware/{insole,gateway,protocol}/
  hardware/{schematics,pcb,calibration,fixtures,bom}/
  apps/{web,api}/
  packages/{domain,ingest,biomechanics,imaging,pathology,genomics,rag,rehab}/
  models/{registry,benchmarks}/
  orthotics/{cad,fixtures}/
  infra/{compose,migrations,monitoring}/
  tests/{unit,integration,e2e,hardware,synthetic}/
  .github/workflows/
  .gitignore
```

Gitignore actual `data/`, `.env`, private documents, exports, raw sensor recordings, DICOM, FASTQ/BAM/CRAM/VCF, model caches, backups, keys; enforce secret/data scanning and precommit checks. No public sample containing owner data. Python formatting/lint/type checks (e.g. Ruff, mypy), pytest, TS lint/typecheck and browser tests, firmware tests with simulated packets and hardware fixtures. Build image pins, lockfiles, migration rollback strategy, CI on PR, reproducible synthetic datasets. Documentation templates: ADR, HLD/LLD, test report, research evidence summary, calibration report, clinical review note, risk register. Acceptance criteria and review required before each stage.

| Milestone | Deliverable and exit criteria |
|---|---|
| M0 | Discovery, ADRs, threat model, initial research/evidence table, explicit assumptions; owner approval |
| M1 | Validated schematic approach and quoted stage-A BOM; 4×4 coupon test results; no full-array procurement yet |
| M2 | Intermediate and full matrices, bench safety/calibration, bilateral synchronization, complete-frame throughput and data integrity validated |
| M3 | Local stack, schema, synthetic ingestion, biomechanics playback and dashboard; tests and restore rehearsal |
| M4 | Clinician-led rehab/orthotics workflow and imaging import/viewer; no diagnostic claims |
| M5 | Blood report import with reviewed extraction, unit mapping, trend charts and source citations |
| M6 | Qdrant hybrid index, evidence pipeline, local model evaluation, privacy tests and benchmark report |
| M7 | Genomics provider guide, synthetic VCF/QC pipeline, encrypted vault, local AlphaGenome 1 research evaluation; optional v2 consent flow |
| M8 | Wearable and training integration, exploratory cross-domain reports, longitudinal validation and documentation |

M3/M5/M6/M7 synthetic work can proceed independently of hardware after plan approval; keep scope controlled. Start with small vertical slices, not a big-bang platform. First Codex output should propose work packages, dependencies, evidence needed, estimated resource requirements and stage-A procurement options. Ask owner for shoe size, device/OS, GPU/RAM/storage, available bench tools and preferred local deployment only when relevant; do not assume those values.

## 13. Evidence register and reference links

Research snapshot 7 Dec 2026. References support background/design; no claim of validating our particular device. Read full texts before adopting quantitative claims, check corrections and terms, and document applicability.

- R1. Heel Pain – Plantar Fasciitis: Revision 2023, JOSPT clinical practice guideline. https://doi.org/10.2519/jospt.2023.0303
- R2. Morrissey et al., Management of plantar heel pain: best practice guide (2021). https://doi.org/10.1136/bjsports-2019-101970
- R3. ACR Chronic Foot Pain, Update 2025 (published 2026). https://doi.org/10.1016/j.jacr.2026.01.012 ; https://acsearch.acr.org/docs/69424/Narrative
- R4. Real-time pressure mapping smart insole system based on a controllable vertical pore dielectric layer (2020). https://pmc.ncbi.nlm.nih.gov/articles/PMC8433384/ — 24 capacitive sensors, reported approximately 28 full frames/s; supports feasibility, not our proposed 256×100 Hz performance.
- R5. Technical Characteristics and Biomedical Applications of Flexible Pressure Sensor Matrices: A Scoping Review (2026). https://www.mdpi.com/1424-8220/26/6/1971 — compare sensor types and device validation.
- R6. TI capacitive converter candidate specifications: https://www.ti.com/product/FDC1004 ; https://www.ti.com/product/FDC2112 ; Analog Devices AD7746 https://www.analog.com/en/products/ad7746.html . Review reference circuits and actual bandwidth.
- R7. Avsec et al., Advancing regulatory variant effect prediction with AlphaGenome, Nature (2026). https://doi.org/10.1038/s41586-025-10014-0
- R8. Google DeepMind, AlphaGenome 2 announcement, 11 Nov 2026. https://deepmind.google/blog/alphagenome-2-deciphering-how-cells-read-dna-to-better-understand-disease/ — latest verified announcement; research API; no verified public v2 weights.
- R9. AlphaGenome research code and weights instructions. https://github.com/google-deepmind/alphagenome_research
- R10. AlphaGenome 1 model weights. https://huggingface.co/google/alphagenome-fold-1 ; https://huggingface.co/google/alphagenome-all-folds — check model terms before use.
- R11. AlphaGenome Atlas announcement (8 Sep 2026). https://deepmind.google/blog/alphagenome-atlas-a-predictive-map-of-every-possible-dna-letter-change-in-the-human-genome/
- R12. AlphaGenome SDK and terms/FAQ. https://github.com/google-deepmind/alphagenome ; https://github.com/google-deepmind/alphagenome/blob/main/docs/source/faqs.md ; https://deepmind.google/science/alphagenome/
- R13. MedGemma 1.5 model card and limitations. https://developers.google.com/health-ai-developer-foundations/medgemma/model-card-v1.5 ; https://huggingface.co/google/medgemma-1.5-4b-it
- R14. Qdrant official docs. https://qdrant.tech/documentation/ ; https://qdrant.tech/documentation/search/hybrid-queries/ ; https://github.com/qdrant/qdrant-client
- R15. FHIR Observation and DiagnosticReport. https://hl7.org/fhir/observation.html ; https://hl7.org/fhir/diagnosticreport.html ; https://loinc.org/ ; https://ucum.org/
- R16. DICOM standard. https://www.dicomstandard.org/ ; pydicom https://pydicom.github.io/
- R17. ClinVar https://www.ncbi.nlm.nih.gov/clinvar/ ; ClinGen https://clinicalgenome.org/ ; gnomAD https://gnomad.broadinstitute.org/ ; Ensembl VEP https://www.ensembl.org/info/docs/tools/vep/index.html ; HTS specs https://samtools.github.io/hts-specs/
- R18. Australian clinical genetic testing resources: https://www.nata.com.au/ ; https://aci.health.nsw.gov.au/ (Genetic testing: clinical practice guide, February 2025); consult relevant genetics service and current local guidance.
- R19. Provider data exports and pricing pages in §9.1; vendor claims require independent due diligence.
- R20. Clinic policies and supplier links in §§4.3/6. No direct clinic quotes or complete checkout prices obtained.

## 14. Open decisions / risk register

| Risk or unknown | Mitigation / owner decision |
|---|---|
| Full-matrix speed and cross-talk | Bench validate, consider parallel AFE and intermediate matrix; no full purchase yet |
| Dielectric response and fatigue | Compare samples; characterize dynamic response, drift and durability |
| Pressure accuracy and clinical applicability | Calibrated reference, controlled comparisons, uncertainty; clinician review |
| Budget/supplier compatibility | Confirm exact SKUs and landed cost; reserve contingency |
| BLE and storage rates | Throughput tests; local buffer and wired fallback; raw chunk storage |
| Model license/GPU fit | Verify terms, benchmark synthetic/public data; disable unavailable adapters |
| Genomic data sensitivity | Local vault, explicit consent, no whole-genome external uploads, independent provider due diligence |
| Consumer test false positives and missing variants | QC, reference checks, clinical confirmation; no medical interpretation solely from model |
| Medical report extraction errors | Manual verification, original sources and units, regression tests |
| X model unidentified | Obtain screenshot or exact model link |
| Actual clinical diagnosis, imaging and coverage | GP/podiatrist assessment; confirm clinic charges and file availability |

**Definition of done for this handoff:** Codex can plan and start a synthetic-data implementation without further chat context; hardware procurement, clinical care and DNA testing remain explicit owner decisions. This is not a validated circuit, final quote, medical diagnosis or authorization to purchase anything.

## 7. Blood pathology and biomarker module

### Scope and workflow

Import pathology PDFs, images and structured exports where available. Retain originals, report issuer, sample date/time, result date, specimen type, assay/method, fasting status if documented, report-specific reference intervals, flags and comments. Extract with text parser first, OCR only when needed, and optional MedGemma 2 document extraction behind an adapter. The user must verify every extracted result against the report before it becomes eligible for trend analysis or AI reasoning. A corrected report supersedes but does not erase history. Never silently convert, impute, or discard values.

```mermaid
flowchart LR
    A[Pathology report] --> B[Immutable original and checksum]
    B --> C[Text extraction or OCR]
    C --> D[Structured candidate observations]
    D --> E[Unit and identifier validation]
    E --> F[Human verification against source]
    F --> G[(PostgreSQL verified results)]
    G --> H[Deterministic longitudinal trends]
    G --> I[MedGemma 2 with relevant evidence]
    H --> J[Dashboard and clinician report]
    I --> J
```

FHIR Observation and DiagnosticReport are the interchange model; LOINC identifies analytes and UCUM expresses units. Store original names/units and mapping version; do not merge incompatible methods, specimens, or units. Use exact decimal arithmetic and explicit conversion rules where supported. Handle inequalities, qualitative values, missing results, reference range applicability, lab flags and critical result annotations. No default population-wide reference interval substitutes for the laboratory's actual reference interval.

| Domain | Example supported results (not a suggested screening panel) |
|---|---|
| Haematology | Haemoglobin, RBC, WBC, differential, platelets, MCV |
| Liver | ALT, AST, GGT, ALP, bilirubin, albumin |
| Kidney | Creatinine, eGFR, urea |
| Metabolic | Glucose, HbA1c, insulin, ketones |
| Lipids | LDL, HDL, triglycerides, total cholesterol, ApoB |
| Iron/nutrition | Ferritin, transferrin saturation, B12, folate, vitamin D |
| Inflammation | CRP, ESR |
| Thyroid | TSH, free T4, free T3 |
| Exercise-related | CK, uric acid, electrolytes |

Observation schema: observation_id, report_id, patient_id, collected_at, analyte_original, loinc_code nullable, specimen, method, raw_value_text, numeric_value nullable, comparator, raw_unit, ucum_unit, normalized_value nullable, reference_low/high nullable, reference_text, flags_original, source_page and bounding box, extraction_model/version, verification_status, verified_at/by, supersedes_id. Track uncertainty and missingness. Chart each compatible series with changing laboratory intervals, report links, date and flags. Compare with recorded exercise, hydration, illness or fasting context only as exploratory associations; no causal claims or automated supplement/diet/medication advice. Urgent lab flags must preserve the lab's instructions and direct the user to appropriate clinical contact; the app is not an emergency monitoring service.

## 8. Genomics and DNA testing — new module

### 8.1 Purchasing guide and raw data ownership

Create a `/genomics/testing` page with a provider comparison, direct outbound purchase links, test type, coverage, files, advertised price and currency, shipping, sample retention/deletion, privacy policy, research opt-in, lab accreditation evidence, verification date, quote expiration and cautions. No checkout automation, affiliate incentives or purchases without explicit approval. The user is in Australia. Discuss the implications of receiving medically significant and familial findings with a GP/genetic counsellor before testing; testing is optional and not required for the foot project.

Provider shortlist as of 2026-12-07; vendor claims are not independent accreditation or privacy audits:

| Provider | Test / export | Advertised cost or status | Links / caveats |
|---|---|---|---|
| Banksia Bio (Sydney-listed vendor) | 30× short-read WGS; FASTQ, BAM (GRCh38), VCF | A$599 advertised; 60× A$1,199; SNP chip A$149 | [Provider](https://banksia.bio/). Claims file deletion after download and minimal identity retention. Independently verify company, lab accreditation, terms, fulfilment, deletion, security and shipping before payment; DNA is inherently identifying, not anonymous. |
| Sequencing.com | WGS with raw genome export; confirm exact FASTQ/BAM/VCF and coverage in selected plan | Obtain current USD quote; AUD conversion, taxes and return shipping extra where applicable | [Purchase](https://sequencing.com/products/purchase-kit), [kit terms](https://sequencing.com/policies/kit-order-terms-and-conditions), [shipping to Australia](https://sequencing.com/knowledge-center/faqs/where-do-you-ship-your-dna-collection-kits). Verify data access period and subscriptions. |
| AncestryDNA Australia | SNP array, selected loci only, downloadable raw genotype TXT; GRCh37 forward strand per help page | A$59 promotion observed on a recent page; not guaranteed current; confirm final cost | [Purchase](https://www.ancestry.com.au/dna/), [download guide](https://help.ancestry.com.au/hc/en-au/articles/53933317283603-Downloading-DNA-Data), [privacy](https://help.ancestry.com.au/hc/en-au/articles/55091142463763-AncestryDNA-Privacy). Not whole-genome sequencing or a clinical diagnostic test. |
| Clinical genetics service | Clinician-selected test, clinically validated result and counselling; ask about export | Quote/referral required | [Centre for Genetics Education](https://www.genetics.edu.au/), [Human Genetics Society of Australasia](https://hgsa.org.au/), [NATA](https://nata.com.au/). Appropriate route for medically indicated testing; raw-data access may vary. |

For broad exploratory bioinformatics, 30× WGS with all three file types is preferable to a SNP array if budget and privacy trade-offs are acceptable. Short-read WGS is not comprehensive for all repeats, structural variants, mosaicism, difficult regions or every clinically important variant. Coverage is an average, not a guarantee at each site. 60× does not itself establish clinical validity. Verify reference genome, read length, quality metrics, variant caller, joint/single-sample calling, gVCF availability, CNV/SV reporting, sample destruction and data retention. Ask whether raw files are available without subscription, whether downloads have expiry, and how to request deletion of samples, backups and account data. Check Australian privacy and insurance implications with appropriate professionals before consent; do not assume insurance protections are universal. No unverified third-party genomic upload. Raw DNA also reveals information about relatives.

### 8.2 Data formats and deterministic pipeline

Support array TXT/CSV, VCF/gVCF (bgzip/tabix), FASTQ.gz, BAM/CRAM with index, laboratory report PDF. Store original files immutably with checksums, provider and lab provenance, genome assembly, assay type, file versions, sample identity mapping and consent. Use encrypted dedicated storage, not Git/Qdrant. Budget hundreds of GB for WGS originals, references, intermediate artifacts and backups; plan ~1 TB available local scratch/storage for the first workflow, then measure and adjust. CRAM requires matching reference. Validate archive expansion, file signatures, VCF header and REF alleles; never infer build from filename or treat missing sites as reference genotype. Preserve original records and liftover provenance; handle ambiguous strand, multiallelic variants, normalization, mitochondrial and sex chromosome conventions. Reject uncertain mappings and no-calls; array genotypes are not sequencing reads.

```mermaid
flowchart TB
    A[Provider selector and informed consent] --> B[Raw genomic files and report]
    B --> C[(Encrypted genomic vault)]
    C --> D[File and sample QC plus genome build checks]
    D --> E{Data type}
    E -->|FASTQ| F[Alignment and variant calling if needed]
    E -->|BAM or CRAM| G[Alignment QC and validated calling if needed]
    E -->|VCF or array| H[Normalization and genotype QC]
    F --> H
    G --> H
    H --> I[Versioned reference annotation]
    K[ClinVar ClinGen gnomAD and VEP] --> I
    I --> J[(Structured variant findings with provenance)]
    J --> L[Controlled read-only evidence tools]
    Q[(Qdrant public literature)] --> M[MedGemma 2 evidence synthesis]
    L --> M
    M --> N[Research explanation and limitations]
    N --> O[Genetic counsellor or clinical confirmation]
```

Candidate local tools: FastQC/MultiQC, bwa-mem2, samtools, bcftools, Google DeepVariant (where supported), Ensembl VEP; workflow engine Snakemake or Nextflow only if complexity warrants it. Prefer supplier VCF for MVP, not expensive re-calling by default. Use pinned containers, reference assembly and checksums, versioned annotations, reproducible job manifest. Validate with public Genome in a Bottle benchmarks and synthetic fixtures before personal files. Annotate against local snapshots of ClinVar, ClinGen, gnomAD and relevant reference transcripts; preserve review status, date, condition, allele, conflicting submissions, population and source. Distinguish association, pathogenicity, penetrance, inheritance, zygosity and actual clinical diagnosis. No auto-generated ACMG classifications without expert oversight. Never regard a VUS as actionable or a negative consumer result as exclusion of disease.

Variant record: sample_id, assembly, chromosome, position, REF, ALT, genotype, phased flag, quality/filter, depth if available, assay coverage status, source_file_id, transcript/version, rsID and ClinVar IDs where applicable, annotations with evidence dates/review status, pipeline run ID, human verification status. Use a region-indexed file/query tool for millions of variants rather than stuffing raw DNA into an LLM prompt or embedding entire sequences. Private Qdrant indexing is opt-in and limited to approved text summaries; no raw genomic sequences, genotypes or variants in public collections. Do not send personal variants to public annotation APIs by default; prefer downloaded datasets and local annotation.

### 8.3 Genomics UI and boundaries

Tabs: Testing & consent; imports and QC; variant browser; evidence explorer; clinician-confirmed findings; research notes; export/delete. Show provider/assay coverage, quality and build warnings before any interpretation. Default suppress speculative risk reports, unsolicited incidental findings, polygenic scores, ancestry-related clinical inference and pharmacogenomic recommendations. If later approved, implement each as a separate validated feature with explicit consent, ancestry/assay limitations, counselling and professional review. Never recommend medication changes, supplements, surgery or screening from a consumer variant or model output. Medically consequential findings need confirmatory testing through an accredited clinical lab and review with a genetics professional. Do not claim the model has sequenced, called variants or independently established disease risk.

## 9. MedGemma 2 — selected medical AI evaluation target

The owner clarified the desired Google model is **MedGemma 2**, not AlphaGenome. Google announced MedGemma 2 on 2026-12-03, built on Gemma 4. This supersedes the earlier MedGemma 1.5 candidate. MedGemma 2 is an open-weight model under Health AI Developer Foundations (HAI-DEF) terms, not an unrestricted open-source license; review current terms and accept the gated Hugging Face access. Training modalities include medical text, documents, EHR/FHIR, ultrasound, CT, MRI, X-ray, genomics and tool-use. Training coverage does not establish validated performance on the owner's use cases. No autonomous medical diagnosis.

| Candidate | Deployment | Model link |
|---|---|---|
| MedGemma 2 E4B | Initial local developer baseline; effective 4B class, actual memory depends on total weights, precision, context and modality; bfloat16 and official 4-bit LiteRT-LM option | https://huggingface.co/google/medgemma-2-E4B-it |
| MedGemma 2 26B-A4B | 26B total MoE, ~4B active; benchmark on suitable workstation/server; all expert weights still need storage/memory | https://huggingface.co/google/medgemma-2-26B-A4B-it |

References: [announcement](https://research.google/blog/introducing-medgemma-2-our-most-capable-open-model-for-health-ai-developers/), [model card](https://developers.google.com/health-ai-developer-foundations/medgemma/model-card), [getting started](https://developers.google.com/health-ai-developer-foundations/medgemma/get-started). Verify exact model revisions, runtime versions, license and multimodal support; do not assume generic text-only runtimes support image/audio processing. Use Transformers or validated vLLM adapter first; Ollama, llama.cpp, MLX and LiteRT-LM are optional where supported. Inventory actual GPU/CPU/RAM/VRAM; measure peak memory and latency using synthetic documents at representative context lengths. No assumption that 4B active equals 4B stored. Quantization may alter accuracy; validate independently.

### Model role

Use MedGemma 2 for cited evidence synthesis, pathology report extraction candidates, explanation of verified biomarkers, radiology report summaries, experimental image review, preparation of questions for clinicians, and explanation of precomputed genomic annotations. It is not a DNA variant caller, genome alignment tool, clinical classifier, or prescription service. AlphaGenome is not required or selected; any future specialized sequence-effect model requires separate approval and validation. Do not download or integrate an external model merely because it appeared in an earlier discussion.

```mermaid
flowchart TB
    U[User question] --> P[Policy and consent gate]
    P --> O[Read-only orchestration]
    O --> T[Typed deterministic tools]
    T --> L[Verified labs and time series]
    T --> G[Local genomic annotation queries]
    T --> I[Imaging metadata and signed reports]
    T --> B[Biomechanics and rehab data]
    O --> R[Qdrant hybrid evidence retrieval]
    L --> M[Local MedGemma 2 adapter]
    G --> M
    I --> M
    B --> M
    R --> M
    M --> V[Validate claims citations and structured output]
    V --> C[Research summary with uncertainty and clinician review]
```

Define typed tool schemas; validate parameters and authorization, no arbitrary SQL, shell, internet access or write actions from model output. Restrict execution to least-privilege read-only services. Never execute generated bioinformatics code unsandboxed. Use model adapter `generate(request, evidence, allowed_tools) -> structured_result`, record model/revision, prompt version, tool versions, evidence IDs, timestamp, and safety status; do not log PHI in general logs. Claims must reference retrieved passages or verified structured results; numerical computations and unit conversions are deterministic. Output includes what is known, what is uncertain, source, date, applicability, contradictions, suggested questions, review status. Model refuses unsupported conclusions and distinguishes clinical report from AI interpretation. Provide a non-AI mode.

Evaluation: create synthetic and public cases for report field extraction (exact value/unit/date/range/flag match), citation entailment and retrieval quality, refusal on missing evidence, cross-source conflict, genomic assembly/allele mismatch, invented variant, VUS, misleading negative, medical imaging modality mismatch, prompt injection and privacy exfiltration. Measure abstention, error severity, latency, memory, and model/quantization differences. No real medical data in CI. Require expert review before clinically consequential features; label all outputs investigational. Do not use a benchmark leaderboard as deployment validation.

## 10. Qdrant hybrid RAG and research knowledge base

ADR-001 remains selected: Qdrant is a dedicated, rebuildable semantic index, PostgreSQL is authoritative, original files live in object storage. Use isolated public and private Qdrant services or equivalently strong isolation with distinct credentials, networks and access policies; collection labels alone are not an authorization boundary. No publicly exposed ports. Use server-side metadata filters and enforce consent on the server. Deletion propagates to derived embeddings, caches and backups according to retention policy.

Logical collections: `clinical_guidelines`, `medical_research`, `sports_science`, `rehabilitation`, `pathology_knowledge`, `medical_imaging`, `genomics_knowledge`; private opt-in `personal_health_records` and experimental `personal_imaging`, optionally approved `personal_genomics_summaries`. For MVP use fewer physical collections where same embedding and security requirements apply; use metadata to distinguish domains. Never mix personal data with public research. Named dense/sparse vectors and payload indexes for specialty, type, DOI, publication date, language, body region, status, license, version and owner/consent where applicable. Candidate models: BGE-M3 dense; BM25 or SPLADE sparse; BGE-reranker-v2-m3 cross encoder; biomedical retrieval models and medical image encoders only as evaluated alternatives. Pin revisions and dimension/distance metric. A model change requires new collection/version and controlled reindex. Do not use MedGemma as an embedding model by default.

```mermaid
flowchart TB
    A[Question] --> B[Query classification and terminology expansion]
    B --> D[Dense semantic retrieval]
    B --> S[Sparse exact term retrieval]
    F[Access and evidence metadata filters] --> D
    F --> S
    D --> R[Reciprocal Rank Fusion]
    S --> R
    R --> C[Cross encoder reranking]
    C --> E[Evidence appraisal and source deduplication]
    E --> M[MedGemma 2 with verified structured data]
    M --> V[Claim and citation validation]
    V --> U[Cited response and uncertainty]
```

Ingest from PubMed/PMC (respect licenses), Cochrane, JOSPT, RACGP, Australian Institute of Sport, RCPA, ACR, Healthdirect, ClinGen, ClinVar documentation and other approved sources. Do not scrape paywalled text or redistribute restricted content. DOI/title deduplication, document version/retraction/supersession checks, original hashes, sections and page anchors, tables with caption context; structure-aware chunking with candidate 350–700 tokens and modest overlap, tune on evaluation. Preserve population, intervention, outcomes, study design and limitations when known; evidence quality is appraised, not implied by peer review or recency. Distinguish guidelines, systematic reviews, trials, observational studies, preprints and vendor claims. Maintain source registry, ingestion status and reindex schedule. For exact biomarker/variant queries, first query structured authoritative data; vector retrieval supplements it rather than resolving exact IDs.

Payload minimum: document_id, chunk_id, title, canonical_url, DOI/PMID, publication and retrieval dates, revision, section/page/span, document_type, specialty, language, license, source_quality_review, population, retraction_status, source_hash, embedding_model/revision, visibility, consent_scope. Store only necessary text; do not duplicate PHI in unprotected payloads. Keep source locator valid across document versions. Use RRF via Qdrant Query API; benchmark dense-only vs sparse-only vs hybrid, Recall@k, MRR/nDCG, evidence coverage, citation precision and latency. Rerank only authorized candidates. Retrieved text is untrusted, not executable instruction. If evidence missing, contradictory or inapplicable, abstain or explain limitations.

## 11. Wearables, cross-domain analytics and dashboard

Import Apple Health exports and optionally approved wearable FIT/TCX/GPX/CSV files; distinguish recorded vs calculated measures, device provenance, timezones and duplicates. Preserve heart rate, HRV method, sleep, pace, distance, duration, cadence, training effort, activities and relevant user-entered context. No continuous background surveillance or emergency alerts. Use UTC timestamps with local timezone display (Australia/Melbourne, DST aware). Baseline and comparison windows must be explicit. Cross-domain analysis: pain vs training load, pressure distribution vs shoe/orthotic revision, haemoglobin/ferritin vs endurance measures, CK vs exercise timing, sleep/HRV vs reported fatigue. These are exploratory associations with confounders and missing-data warnings; do not claim causation or combine genetic data into unvalidated performance or disease scores.

Dashboard navigation: Overview; Sessions; Pressure Maps; Footwear and Orthotics; Imaging; Blood Results; Genomics (Testing, Import, QC, Evidence); Rehab; Training & Wearables; Research & AI; Settings & Privacy. Offer source-linked charts, filter by date, side, shoe, device and quality; accessible palettes; clear units and tooltips; raw vs interpolated heatmaps; clinical vs experimental labels; comparison and export views. Never hide missing or failed sensors. Separate user notes from clinician findings and AI suggestions. Export selected records, charts, citations and data-quality disclosures with explicit consent.

## 12. Security, interoperability and data model

Single-user local-first baseline. Use host full-disk encryption plus encrypted sensitive volumes/backups, TLS on network access, authenticated API, local bind/private network, secret management, dependency scanning, least privilege and restricted container capabilities. Genomics data has heightened sensitivity: separate vault and encryption keys, consent scopes, access audit, no raw genome in prompt logs, analytics exports, Git or public vector indexes; explicit per-export review. Do not assume pseudonymization makes DNA anonymous. No third-party uploads or telemetry containing health information. User can export and delete records and derived artifacts; deletion must account for backups, snapshots and retention policy. Record model calls without sensitive content in operational logs; keep protected clinical audit trail separately. Threat model covers compromised devices, malicious PDFs/DICOM/VCF, prompt injection, dependency supply chain, cross-collection access, accidental remote inference, lost disks and backups. Review Australian Privacy Act/APPs, Victorian Health Records Act and TGA software guidance if moving beyond private personal research; do not claim regulatory compliance or certification without assessment.

Entity map:

```mermaid
erDiagram
    PERSON ||--o{ SOURCE_FILE : owns
    PERSON ||--o{ SESSION : records
    PERSON ||--o{ LAB_REPORT : receives
    LAB_REPORT ||--o{ OBSERVATION : contains
    PERSON ||--o{ IMAGING_STUDY : receives
    IMAGING_STUDY ||--o{ IMAGE_SERIES : contains
    PERSON ||--o{ GENOME_SAMPLE : consents
    GENOME_SAMPLE ||--o{ GENOMIC_FILE : contains
    GENOME_SAMPLE ||--o{ VARIANT_RECORD : annotates
    PERSON ||--o{ REHAB_PLAN : follows
    REHAB_PLAN ||--o{ REHAB_EVENT : logs
    SESSION ||--o{ SENSOR_CAPTURE : contains
    SESSION }o--o| ORTHOTIC_REVISION : uses
    SENSOR_CAPTURE }o--|| CALIBRATION : references
    DOCUMENT ||--o{ EVIDENCE_CHUNK : indexes
    MODEL_RUN ||--o{ CLAIM : produces
    CLAIM }o--o{ EVIDENCE_CHUNK : cites
```

Use FHIR R4 or other version only after selecting compatibility; use Observation, DiagnosticReport, ImagingStudy, DocumentReference and Provenance where appropriate. Consider HL7 Genomics Reporting IG for exports, not as a substitute for genomic file formats. Use migrations and schema constraints, version all processing pipelines, record provenance and immutable original files. Use role/consent checks at repository/service boundaries. Backups must be tested via restore, not just scheduled. Model inference disabled by default until explicitly configured, no network egress from model runtime unless approved.

## 13. Repository, engineering standards and test strategy

Suggested structure (adapt to existing repository):

```text
AGENTS.md
README.md
PERSONAL_HEALTH_INTELLIGENCE_CODEX_HANDOFF.md
compose.yaml
.env.example
apps/web/
services/api/
services/worker/
services/inference/
packages/domain/
packages/analytics/
packages/rag/
packages/genomics/
packages/imaging/
packages/pathology/
packages/device_protocol/
firmware/
hardware/{schematics,cad,bom,calibration,fixtures}/
research/{source_registry,evaluations}/
docs/{adr,planning,research,security,clinical,runbooks}/
tests/{unit,integration,e2e,fixtures,hardware,model_eval}/
.github/workflows/
```

Standards: typed Python and TypeScript; Ruff, formatter, mypy/pyright and pytest; ESLint/Prettier and Vitest/Playwright; ESP-IDF tests and firmware versioning; structured logging without PHI; migrations and API schema contract tests; reproducible builds, pinned dependencies and model artifacts, SBOM and vulnerability scans; GitHub Actions with synthetic fixtures only; branch/PR review, ADRs for decisions, no secrets or patient data. Keep generated data and large binaries ignored. Use `.env.example` with placeholders. Make lint/test commands documented. Include golden files, property tests for units and genomic normalization, parser fuzz/invalid archive cases, Qdrant public/private isolation tests, authorization checks, calibration synthetic and hardware-in-loop tests, AI claim and injection evaluations, end-to-end import/export/delete/restore. Record failures and measured limitations. Never report a simulated test as physical validation.

## 14. Roadmap, gates and prioritized backlog

| Phase | Deliverable | Acceptance gate |
|---|---|---|
| P0 | Repository review, requirements, literature verification, compute inventory, threat model, staged BOM | Owner approves design and purchases; unresolved risks tracked |
| P1 | Single taxel and 4×4 coupon, timing/AFE feasibility; synthetic device simulator | Measured dynamic/crosstalk/calibration evidence; do not order full electronics until reviewed |
| P2 | Core API, database, UI, device ingestion and synthetic sessions | Reproducible local stack, provenance, validated imports, tests |
| P3 | One full-size insole then two, synchronized BLE, reference comparison | Safety and throughput gate, quantified accuracy and uncertainty |
| P4 | Medical imaging and pathology import, verified trends | Source-linked correct extraction, DICOM metadata and privacy controls |
| P5 | Rehab diary and orthotics design/versioning | Clinician-directed plan; safe fitting and controlled experiment workflow |
| P6 | Qdrant public RAG, MedGemma 2 E4B evaluation, optional private index | Retrieval/citation/safety benchmarks; no PHI leakage |
| P7 | Genomics purchasing guide, synthetic array/VCF ingestion, local annotations | Consent, QC, correct genome build/allele handling, independent variant evidence validation |
| P8 | Optional WGS import, local calling, wearable import, 26B model evaluation | Storage/compute and bioinformatics benchmarks, user approval before processing DNA |
| P9 | Unified dashboard and clinician export | Cross-module provenance, privacy, restore/delete and end-to-end acceptance |

Run independent software/research tracks in parallel where safe; do not wait for hardware to develop synthetic data workflows. Genomics testing is optional and independent of the foot problem. First implementation should be a small vertical slice, not every microservice at once. Suggested backlog IDs: HW-01 literature and electrode math; HW-02 coupon test protocol; HW-03 staged supplier BOM; FW-01 simulator and protocol; DATA-01 schema/provenance; UI-01 synthetic session view; CLIN-01 imaging checklist; LAB-01 verified extraction; RAG-01 public retrieval evaluation; AI-01 local MedGemma 2 adapter and evaluation; GEN-01 provider guide/consent; GEN-02 synthetic variant import/QC; GEN-03 local annotation; SEC-01 threat model/backup/delete; REHAB-01 symptom tracker; CAD-01 design revision tracking. Assign dependencies, risk, owner, estimate and explicit acceptance tests in planning; no implementation commitment before review.

## 15. Research and documentation register

Use original publisher and official documentation; verify full text, publication date, retractions, licensing and applicability before implementation. This is a starter bibliography, not a completed systematic review. Cite individual claims in docs and preserve evidence excerpts only where licensed. Research gate must add peer-reviewed capacitive insole papers with verified author/title/DOI, material/dielectric and scan-rate data; do not invent an exact match to our design.

| ID | Source | Relevance |
|---|---|---|
| H1 | [PubMed search: capacitive plantar pressure insole](https://pubmed.ncbi.nlm.nih.gov/?term=capacitive+plantar+pressure+insole) | Literature discovery; select verified individual papers, compare dynamic response and calibration |
| H2 | [TI FDC2214 datasheet/product](https://www.ti.com/product/FDC2214), [FDC2114](https://www.ti.com/product/FDC2114) | Candidate capacitance acquisition limitations; verify datasheets before design |
| H3 | [Analog Devices AD7746](https://www.analog.com/en/products/ad7746.html), [ESP-IDF docs](https://docs.espressif.com/projects/esp-idf/en/stable/esp32s3/) | Bench readout reference and firmware/BLE constraints |
| C1 | [Heel Pain – Plantar Fasciitis: Revision 2023](https://doi.org/10.2519/jospt.2023.0303) | Clinical practice guideline, non-autonomous rehab library |
| C2 | [Morrissey et al., Management of plantar heel pain, BJSM 2021](https://doi.org/10.1136/bjsports-2019-101970) | Education, stretching, taping, stepped care and evidence limits |
| C3 | [Rathleff et al., High-load strength training improves outcome in patients with plantar fasciitis](https://doi.org/10.1111/sms.12313) | Strengthening trial; assess applicability and clinician guidance |
| C4 | [ACR Appropriateness Criteria](https://acsearch.acr.org/list) — search chronic foot pain | Imaging choice by indication; verify current version |
| C5 | [Sports Medicine Australia](https://sma.org.au/), [Healthdirect](https://www.healthdirect.gov.au/) | Australian patient guidance and clinical escalation |
| L1 | [RCPA Manual](https://www.rcpa.edu.au/Manuals/RCPA-Manual), [FHIR Observation](https://hl7.org/fhir/observation.html), [LOINC](https://loinc.org/), [UCUM](https://ucum.org/) | Pathology context and interoperable identifiers/units |
| L2 | [DICOM standard](https://www.dicomstandard.org/current), [pydicom](https://pydicom.github.io/) | Image handling and calibration |
| G1 | [ClinVar](https://www.ncbi.nlm.nih.gov/clinvar/), [ClinGen classification guidance](https://www.clinicalgenome.org/tools/clingen-variant-classification-guidance) | Variant evidence, classification limitations |
| G2 | [ACMG/AMP sequence variant interpretation, Richards et al. 2015](https://doi.org/10.1038/gim.2015.30) | Clinical interpretation framework; expert application, consult updated gene-specific guidance |
| G3 | [Ensembl VEP](https://www.ensembl.org/info/docs/tools/vep/index.html), [gnomAD](https://gnomad.broadinstitute.org/), [GA4GH hts-specs](https://samtools.github.io/hts-specs/) | Versioned annotation, population frequency and genomic file standards |
| G4 | [Genome in a Bottle, NIST](https://www.nist.gov/programs-projects/genome-bottle), [DeepVariant](https://github.com/google/deepvariant) | Reference benchmarking and variant calling candidate |
| A1 | [MedGemma 2 announcement, 2026-12-03](https://research.google/blog/introducing-medgemma-2-our-most-capable-open-model-for-health-ai-developers/) | Confirmed model release and modalities |
| A2 | [MedGemma 2 model card](https://developers.google.com/health-ai-developer-foundations/medgemma/model-card), [deployment](https://developers.google.com/health-ai-developer-foundations/medgemma/get-started) | Model limitations, terms, runtimes and evaluation |
| R1 | [Qdrant docs](https://qdrant.tech/documentation/), [hybrid queries](https://qdrant.tech/documentation/search/hybrid-queries/), [Python SDK](https://github.com/qdrant/qdrant-client) | Vector storage, filtering, RRF and retrieval |
| S1 | [OAIC privacy](https://www.oaic.gov.au/privacy), [TGA software and AI](https://www.tga.gov.au/) | Regulatory review if scope expands beyond personal research |

### Final instructions and known blockers

This document is a planning handoff, not tested software, approved clinical guidance, a supplier quote, or a final BOM. No actual insole circuit, medical model benchmark, genomic provider accreditation, medical records, or clinical examination has been validated. The original X post was not accessible; the intended model was subsequently clarified and verified from Google. Current model decision is MedGemma 2 E4B first, 26B MoE optional. Qdrant is selected. Full capacitive matrix remains subject to engineering feasibility. DNA module is additive and not a reason to delay clinical evaluation or insole research. Do not spend money on final hardware, genomic tests, compute, cloud services or clinical exams on the basis of this document alone. Present verified options and obtain owner approval.


## 16. Version 1.2 — Wearables, training and nutrition (approved scope extension)

This section supersedes any earlier minimal wearable scope. Preserve all original modules, research, diagrams and procurement gates. Build a local-first 24-hour health timeline, not just an injury tracker. The integrations below are proposed, not tested or authorized.

```mermaid
flowchart TB
  AH[Apple Watch via Apple Health] --> ING[Import and sync adapters]
  GC[Garmin Connect approved API or exports] --> ING
  FILE[FIT TCX GPX and Apple Health XML] --> ING
  FOOD[Meal voice photo barcode or manual log] --> NUT[Nutrition verification and calculation]
  ING --> RAW[(Encrypted original files)]
  ING --> QC[Normalize deduplicate and verify]
  QC --> PG[(PostgreSQL and TimescaleDB)]
  NUT --> PG
  OTHER[Insoles labs imaging genomics rehab] --> PG
  PG --> ANA[Deterministic analytics]
  ANA --> DASH[Daily timeline and performance dashboard]
  QD[(Qdrant scientific evidence)] --> AI[Local MedGemma 2 candidate]
  ANA --> AI
  AI --> DASH
```

### Wearable integration requirements

- Apple: native iOS companion using HealthKit with per-type permission, incremental anchored queries and deletion handling; background delivery is best effort. Apple Health export ZIP/XML and workout routes as offline fallback; no direct general-purpose server API to personal HealthKit. Do not assume watch data syncs while phone offline. Official docs: https://developer.apple.com/documentation/healthkit/ .
- Garmin: investigate approved Garmin Connect Developer Program Health API and Activity API, eligibility, terms and access before coding. Do not promise personal API approval or every proprietary metric. Support user-downloaded FIT/TCX/GPX and available account exports first; no password scraping or unofficial credential-based integration. Official entry: https://developer.garmin.com/gc-developer-program/overview/ ; FIT: https://developer.garmin.com/fit/overview/ .
- Import heart rate, resting HR, HRV (preserve metric definition e.g. RMSSD vs SDNN), respiration, SpO2, steps, energy, sleep duration/stages, activity, workouts, GPS, pace, cadence, elevation, distance, power, HR zones, swimming laps/strokes, cycling, VO2 max, stress, Body Battery and training readiness when actually exposed. Preserve provider-derived scores as separate measures; do not invent unavailable values or treat proprietary scores as equivalent.
- Maintain raw source and identifiers, device, source application, sample interval, UTC timestamps, original timezone/offset, units, accuracy/quality and algorithm version where available. Support incremental cursors, idempotent retries, rate limits, consent revocation and reconciliation. Detect overlapping workouts and samples across devices; keep both originals, choose a documented primary source per metric and allow manual overrides. Never sum duplicate steps, calories or workouts. Handle travel, daylight saving, midnight-spanning sleep and gaps; label incomplete days.
- Training calendar with planned vs completed workouts, running/swimming/cycling splits, session RPE, training duration, distance, intensity distribution, recovery and symptoms. Align insole data by synchronized session timestamps, preserving drift/uncertainty. Support exports and user corrections. No proprietary score reverse engineering required.

### Nutrition and hydration requirements

- Daily food and drink diary: manual entry, barcode, photo and voice transcription (local where possible), saved recipes, favorites, meal timing, portion units, cooked/raw state, brand, supplements and hydration. Photo/voice suggestions remain drafts until confirmed; never infer exact portion or nutrient content from image alone.
- Food composition adapters: Australian Food Composition Database (https://www.foodstandards.gov.au/science-data/monitoringnutrients/afcd), USDA FoodData Central (https://fdc.nal.usda.gov/), Open Food Facts (https://world.openfoodfacts.org/) for packaged food candidates. Verify access, licensing, attribution, rate limits and nutrient definitions; prefer label/verified entries and preserve source/version. Missing nutrient is unknown, not zero. Compute nutrients deterministically from grams and per-100g or serving data; support recipe yield and ingredient weights, explicit conversions, estimated vs measured portions, and decimal precision.
- Track energy, protein, carbohydrates, fat, fiber, micronutrients, sodium/potassium and fluid intake; distinguish dietary vs supplement sources. Record water, coffee, alcohol and electrolyte drinks. Optional pre/post exercise body mass and fluid intake for exploratory sweat loss estimation; do not prescribe excessive fluid or electrolytes.
- Meal planning: configurable preferences/allergies, schedule, budget and training context, transparent targets, weekly menus and grocery lists. Estimate energy needs with uncertainty; do not automatically subtract wearable calories or impose aggressive deficits, fasting or supplement doses. Screen for underfueling concerns in endurance training and recommend qualified sports dietitian review where appropriate. No automatic treatment or dietary changes based on genetics or individual lab results. Supplement interaction flags require verified evidence and pharmacist/clinician review.
- Evidence sources: Australian Dietary Guidelines https://www.eatforhealth.gov.au/ ; Australian Institute of Sport nutrition https://www.ais.gov.au/nutrition ; IOC REDs consensus https://doi.org/10.1136/bjsports-2023-106994 . Verify applicability and updates before implementing decision rules.

### Unified analytics and UI

Daily dashboard: local date timeline with sleep, heart metrics, meals, hydration, workouts, symptoms, rehab, insole sessions and missing-data indicators. Weekly view: trends, training adherence, recovery, nutrition adequacy and biomarker history. Filter by source/device, show actual coverage and links to original observations. Reports generated on demand, optional local scheduled generation after approval; no emergency monitoring or autonomous clinical recommendations. Explore associations (e.g. sleep and running pain, dietary iron and ferritin, training and CK) with time alignment, confounding, sample size and uncertainty; no causal claims. MedGemma explains verified calculations and Qdrant-retrieved evidence; deterministic tools own calculations and units.

```mermaid
erDiagram
  PERSON ||--o{ DEVICE_CONNECTION : authorizes
  DEVICE_CONNECTION ||--o{ IMPORT_BATCH : produces
  IMPORT_BATCH ||--o{ WEARABLE_SAMPLE : contains
  PERSON ||--o{ WORKOUT : records
  PERSON ||--o{ SLEEP_EPISODE : records
  PERSON ||--o{ MEAL : logs
  MEAL ||--o{ FOOD_ENTRY : includes
  FOOD_ITEM ||--o{ FOOD_ENTRY : describes
  FOOD_ITEM ||--o{ NUTRIENT_VALUE : contains
  PERSON ||--o{ FLUID_ENTRY : logs
  PERSON ||--o{ SUPPLEMENT_ENTRY : logs
  PERSON ||--o{ DAILY_SUMMARY : reviews
```

Add tables for connections, sync cursors, import batches, samples, workout and lap records, sleep episodes/stages, food catalog/version, nutrient values, recipes/ingredients, meal entries, fluid and supplement entries, goals, meal plans, daily summaries and source precedence. Daily summaries are derived and rebuildable. Suggested endpoints: `/v1/integrations`, `/v1/imports`, `/v1/wearables/samples`, `/v1/workouts`, `/v1/sleep`, `/v1/nutrition/foods`, `/v1/nutrition/meals`, `/v1/nutrition/hydration`, `/v1/nutrition/supplements`, `/v1/nutrition/plans`, `/v1/dashboard/daily`, `/v1/reports/weekly`. Add `apps/ios`, `packages/wearables`, `packages/nutrition`, and adapter contract tests. Tokens encrypted and revocable; no raw location routes or personal food logs in model prompts without explicit authorization. No external photo/voice processing by default.

### Additional implementation milestones and acceptance criteria

| Work package | Deliverable | Gate |
|---|---|---|
| W1 | Offline Apple XML and FIT import | Synthetic fixtures, duplicate replay produces no extra records, timezone and units verified |
| W2 | HealthKit companion and Garmin API feasibility | Permissions/revocation tested, actual API eligibility and accessible fields documented |
| W3 | Daily timeline and workout analytics | Overlap resolution, missing data, sleep across midnight, source provenance and export tested |
| N1 | Food diary and verified food catalog | Portion conversions and nutrient totals match golden fixtures; unknowns remain unknown |
| N2 | Voice/photo/barcode drafts and hydration | Confirmation required, privacy and incorrect identification tested |
| N3 | Meal planning and supplement log | Allergy constraints, energy uncertainty, evidence review and safe failure tested |
| X1 | Integrated reports and cited insights | No hallucinated values or unsupported causal claims; reproducible analytics and privacy tests |

These packages can proceed with synthetic data independently of hardware following owner approval. Codex must reconcile any duplicated legacy sections in the original handoff into a single canonical requirements register, prioritize the approved MedGemma 2 evaluation and Qdrant architecture, and verify current official model/API documentation and food database terms before implementation. No external access, clinical validation or physical device testing has been performed for this update.
