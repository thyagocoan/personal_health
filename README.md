# Personal Health Intelligence Platform

**A private health companion that lives on your computer.**

Wearable data, lab exams with full history, recent public studies on common lab tests, workouts and meal plans, side by side. Built to help you prepare better questions for your doctor, not to replace one.

Your health data is scattered across devices, lab PDFs and apps. This project brings them together on your computer. Your health records stay there unless you choose to send them. The one exception on by default is map images for workout routes (see Privacy first).

> Already running it? The [user guide](docs/USER_GUIDE.md) covers every page and task.

<p align="center"><img src="docs/images/research-pipeline.gif" alt="Animated research pipeline: public sources on the left flow through download, chunking, vectorising and AI summaries to a searchable library. Synthetic counts." width="760"></p>


## Five things side by side

### Wearable data
Your iPad sends Apple Health exports over your home Wi-Fi, through the Health Auto Export app, to a receiver on your PC. The dashboard shows activity, sleep, vitals and body measurements, with favourites, daily goals and history charts. A missing day is never drawn as zero. [Set-up](docs/architecture/HEALTH_AUTO_EXPORT.md)

### Lab exams with full history
- **Blood panels.** Every saved result with its history and change over time. Each value is shown against the range printed on its own report.
- **Next exams.** A planning tab lists next test dates you set yourself or that your own test request printed, each with its source. The app does not decide when a test is due.
- **Report import.** Upload a PDF and the values are read on your PC. Reading scanned PDFs in the containers is not switched on yet. An optional AI cross-check reads the page a second time. A value is saved as machine-checked only when both readings agree; everything else waits for your review.

### Recent studies on common lab tests

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/research-pipeline-dark.png">
  <img src="docs/images/research-pipeline-light.png" alt="The research pipeline on the System page, with synthetic counts." width="760">
</picture>

A research library of public studies from PubMed, Europe PMC, ClinicalTrials.gov, medRxiv, bioRxiv, Crossref and OpenAlex, stored and searched on your PC. A daily job adds new papers on the topics in your research settings. Search combines meaning and keywords. Each paper links to its source.

### Workouts
Apple Health workouts with summary, route, heart rate, pace, elevation, and splits, segments and laps, where the export includes them. Health stats puts the weekly training plan from your Profile beside the workouts you recorded. By default, route maps load map images from OpenStreetMap, which sees the map area but not the route or any health data. In Profile you can choose **Ask each time** or **Off**.

### Meal plans
Plan meals from a local food library built from public food databases (AFCD and USDA FoodData Central). Set targets within the bounds shown (app limits, NHMRC ranges and an energy floor from your own resting energy), add any bounds from your clinician, and solve a weekly plan. Only the listed allergens are checked, from each food's generic name in the source data, and cross-contact is not checked, so always check labels. Meal planning uses no AI.

### Also included
- **Medicines and journal.** A medicines list you keep yourself, and dated notes on a timeline. The app does not check interactions or suggest changes.
- **Calendar.** One downloadable file with accepted meals, planned training, recorded workouts and test reminders.
- **Ask me.** An AI chat that answers from the research library, to help you prepare questions. Answers are AI-written, cite their sources and are not checked by a person. It uses your own records only when you turn that on, one conversation at a time.
- **One System page.** Everything runs in Docker containers. A web page shows each service, background jobs with live progress, backups, restore drills and your recovery key.

## Privacy first

- **Local by default.** Your records, documents and search index stay on your PC. The dashboard listens only on `127.0.0.1`. One exception is on by default: workout route maps load map images from OpenStreetMap in your browser. OpenStreetMap sees your IP address and the map area around each route you view, which can show roughly where you live, but not the route line or any health data. To stop this, choose **Ask each time** or **Off** in Profile.
- **Encrypted.** Documents, original uploads and saved conversations are encrypted inside the database. Backups are encrypted, and a recovery key that only you hold can bring them back. Other records, such as results and Apple Health readings, rely on your drive's encryption, so turn on BitLocker or Device Encryption.
- **AI only when you choose.** AI features are off until you turn them on and add your own OpenRouter key. Ask me shows your records before they are sent, unless you turn that preview off.
- **One switch for your records.** **Stop all sharing now** stops every feature that sends your saved health records. Questions you type in Ask me or the research chat still go to OpenRouter, so read them before you send. What was already sent cannot be recalled.
- **Zero data retention.** Requests ask OpenRouter to use only providers with a zero-data-retention policy that do not train on the data. This PC cannot check that providers keep to it. The lab-report AI check sends whole page images, including your name and date of birth, so set your OpenRouter account's privacy setting to zero data retention only.
- **No real data here.** This repository holds code and synthetic test data only.

## What it is not

This is a companion for research and education. It is built to help you prepare better questions for your doctor, not to replace one. It does not diagnose. It does not advise on treatment or doses, or decide when a test is due. Those decisions belong with your clinician.

Reference ranges and high or low flags come only from your own lab reports. AI-written content is labelled, cites its sources and is not checked by a person. Machine reading can be wrong, so check the original report when a value matters to you.

## Architecture at a glance

```text
iPad (Health Auto Export) --HTTPS, home Wi-Fi--> receiver
                                                    |
browser on this PC --> dashboard (127.0.0.1:3110) --+--> PostgreSQL (records, research)
                            |                       +--> Qdrant (search index)
                            |                       +--> OCR service (scanned PDFs)
                            v
                       egress proxy --> OpenRouter (AI, optional), research sources,
                                        Hugging Face (search model), update check
browser --> OpenStreetMap (map images, workout page only)
```

- **Backend:** Python 3.12 and FastAPI, serving plain HTML and JavaScript dashboard pages.
- **Storage:** PostgreSQL 17 for records and the research library. Qdrant for semantic and keyword search.
- **Search model:** multilingual e5-large. Your searches and your own records are processed on your PC. Public papers can be indexed in bulk with the same model through OpenRouter after a match check, unless that is set to `never`.
- **Workers:** background jobs for health data, research updates, backups and restore drills.
- **Network:** containers are set up to reach the internet only through an egress proxy with a fixed list of hosts: OpenRouter, the research sources, Hugging Face for the search model, and the update check. AI calls go through it only when you turn them on. Map images for workout routes are fetched by your browser directly from OpenStreetMap, not through the proxy.
- **Runtime:** Docker Compose, with hardened, non-root containers.

The full design is in [CONTAINER_PLATFORM.md](docs/architecture/CONTAINER_PLATFORM.md).

## Quick start

You need Windows with Docker Desktop (Linux containers), Git and an encrypted system drive. Run these in PowerShell.

1. Clone the repository and open its folder.
2. Copy `containers\platform\platform.env.example` to `%LOCALAPPDATA%\PersonalHealth\platform.env`. Fill in your own values: the receiver address, your time zone and a backup folder outside any cloud-sync folder. The template explains each one.
3. Build and start everything:

   ```powershell
   $env:PHI_REV = git rev-parse --short=12 HEAD
   $env:APT_REFRESH = "$env:PHI_REV-$(Get-Date -Format yyyyMMdd)"
   $env:PHI_CHECKOUT = (Get-Location).Path
   docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml up -d --build --wait
   ```

4. Open `http://127.0.0.1:3110/system` and work through the **Set-up** checklist: storage check, recovery key, receiver, keys, schedules and backups.

Never run `docker compose ... down -v`: it deletes your data volumes. Start, stop, update and back up are covered in the [user guide](docs/USER_GUIDE.md#run-everything-in-containers). The firewall rule for the receiver and the move from an older install are in the [cutover runbook](docs/runbooks/CONTAINER_CUTOVER.md).

## Project status

This is a personal project under active development. It is built and tested for one owner on one Windows PC, so expect rough edges elsewhere. A fresh install on another PC has not been tested end to end. Some features are designed but not built yet; the user guide says which. It comes with no warranty.

**Licence:** [MIT](LICENSE).

## Learn more

- [User guide](docs/USER_GUIDE.md): how to use each page.
- [Architecture decisions (ADRs)](docs/adr/README.md): why it is built this way.
- [High-level design](docs/architecture/HLD.md) and [all architecture documents](docs/architecture/).
- [Security and recovery](docs/security/RECOVERY.md).
- [Project charter](docs/project/PROJECT_CHARTER.md) and [current status](docs/project/STATUS.md).
