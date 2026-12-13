# Personal Health user guide

This is the owner's guide to running and using the system. For an overview of the project, see the [README](../README.md).

Open the [Personal Health dashboard](http://127.0.0.1:3110) on Windows to view Apple Health readings and workouts. It opens on the PC without an app password. [Daily iPad setup and Windows startup](architecture/HEALTH_AUTO_EXPORT.md)

In **Body explorer**, drag the reference figure or use the rotation controls. Choose a region to see recorded readings, their dates, and where a reading is unavailable. **All readings** lists every imported numeric metric.

**Overview** starts empty. Open a category from the left menu and use a star to add a card or section. **Latest readings** appears above **Last 7 days**, which charts recorded history for compatible favorites. Favorites are saved in that browser. The trend window follows the selected activity date. Open **Sleep** to choose between sleep, steps, exercise, active or resting energy, and walking and running distance.

Use [Profile setup](http://127.0.0.1:3110/profile) to enter personal details and measurements. Under **Daily goals**, set up to three targets from steps, active energy, exercise time, sleep, distance and resting energy. Overview then shows a progress ring for each goal and a seven-day strip. It opens on the last completed day, and a day without a recorded total shows a dashed ring. In [Clinical records](http://127.0.0.1:3110/records), upload reports and requests, and check detected results against their source pages. Plan next exams on [Blood panels](#blood-panels-results-and-next-exams).

## Start, stop and check the system

The system runs in containers. Check and control it on the [System page](http://127.0.0.1:3110/system), and start or stop it with the commands under [Start and stop](#start-and-stop) below.

The old `health` command no longer starts or stops anything. `.\health` only prints where the system is controlled now. It is kept for one purpose: rolling back to the old Windows sign-in tasks with the [cutover runbook](runbooks/CONTAINER_CUTOVER.md#rollback), until the rollback window closes. There it needs `-Legacy`:

```powershell
.\health -Legacy status                           # the two old tasks and who holds ports 3110 and 8743
.\health -Legacy start -Only dashboard,receiver   # rollback only, after the containers are stopped
```

With `-Legacy`, `start` and `stop` act only on the old dashboard and receiver tasks. They refuse storage and the mobile backend, which now belong to the containers. `-WhatIf` shows the steps without doing them.

## Run everything in containers

The whole system can run in Docker containers and be controlled from the [System page](http://127.0.0.1:3110/system). The dashboard keeps the same address. The move from the Windows sign-in tasks is done once, with the lead, using the [cutover runbook](runbooks/CONTAINER_CUTOVER.md). Until then the System page only says that it works in containers. [Design](architecture/CONTAINER_PLATFORM.md)

The System page and Ask me are not in the left menu yet. Open them by their address.

The System page shows codes and counts only, never health values. Its sections:

- **Set-up.** A checklist for the first start. Do step 1, **Check storage**, first. Tick that BitLocker or Device Encryption is on for the system drive; a container cannot check this. The other steps can be done in any order: recovery key, receiver, OpenRouter keys, spending caps, search model, first research run, schedules and backups. The list stays until each step is done or skipped.
- **Data move.** Progress of copying your data from the old profile into the new database. The lead runs it; there is nothing to do here.
- **Services.** Each service shows its state (Running, Starting, Needs attention, Not heard from in the last minute, or Not reporting), since when, and its build. **Restart** is offered for the dashboard, the Apple Health receiver and the two workers. A restart asks the service to finish what it is doing and exit; Docker then starts it again. This takes about a minute. A job running on a worker stops at a clean point and is marked Interrupted. The database and the search index cannot be restarted here.
- **Jobs.** Each background job shows its schedule, next run and last run. **Run now**, **Pause schedule**, **Resume schedule**, **Edit schedule** and **Cancel run…** appear where the job allows them. A cancelled job stops at its next clean point, which can take up to a minute and a half. Work it has finished is kept. While a job runs, the card shows progress, counts and a short log. Research runs daily at 14:30 and the backup at 13:00 unless you change them.
- **Storage.** Sizes of the databases, the search index and the Docker disk. A size that is not reported says so; it is never shown as zero.

**"Finished" on a service.** **Set-up check (init)** is a one-shot service. It runs once each time the system starts, checks and prepares storage, then exits. **Finished**, with the time it finished, is its normal state. It does not mean the service stopped or failed.

### Start and stop

The web cannot start a stopped container or rebuild the code. Use Docker Desktop, or these commands in PowerShell from the project folder. Set the two variables first in each new window:

```powershell
$env:PHI_REV = git rev-parse --short=12 HEAD
$env:PHI_CHECKOUT = (Get-Location).Path
docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml up -d --wait   # start
docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml stop           # stop everything
```

`PHI_REV` must name a build that already exists. Quitting Docker Desktop also stops everything. `stop` keeps all data. Never use `down -v`: it deletes the data volumes.

### Backups

Backups are encrypted and kept in the backup folder on this PC. **Back up now** makes one at any time. The card shows the newest backup, its kind and size, and the last restore drill. The kinds are:

- scheduled (daily, 13:00 by default);
- made by hand;
- made before a database update;
- made before an update;
- made before a data reset.

Scheduled backups are kept as 7 daily and 4 weekly sets. Every other kind stays until you remove it.

**Run restore drill** restores the newest backup into a separate scratch database, checks it, then removes it. Your data is not changed.

**Restore from backup** is for an empty system, for example after a Docker Desktop reset. It is offered only while the health database is empty. Choose a backup set and type your recovery key. The restore fills the databases, puts back the keys from that set, and restarts the dashboard and receiver. Sharing is always stopped after a restore; resume it yourself. Restoring over existing data is not a button. It is a runbook step for the lead, with your go-ahead.

### Recovery key

The recovery key, with the backup folder, brings everything back after a Docker reset. Backups made before you save a key cannot be restored after a Docker reset.

1. **Issue.** Press **Show recovery key**. The key is 13 groups of five characters, and it is shown once only. Write it down and keep it away from this PC and the backup folder.
2. **Confirm.** Type the whole key back. It becomes the key in use only when it matches. Spaces and dashes are ignored, O is read as zero, and I or L as one. A key you do not confirm is dropped after 24 hours.
3. **Rotate.** **Rotate recovery key…** first asks for the key in use now. It then shows a new key once, for you to confirm. Until you confirm it, the old key stays in use. After you confirm, a backup sealed to the new key is taken. Older backups still open only with the old key, so keep it while any of them remain. Scheduled ones go about 5 weeks later; other kinds stay until you remove them.
4. **Reset.** If you no longer have the key in use, or another program on this PC may have confirmed a key before you, reset it from a terminal. The web cannot do this. Follow the [recovery key reset](security/RECOVERY.md#recovery-key-reset-container-platform) steps. A reset does not change your data. Older backups still need the old key.

### OpenRouter keys and spending

Keys are write-only. After you save a key, the page shows only whether one is set, when, and what OpenRouter said when it checked it. Set a spending limit on each key at openrouter.ai as well.

**Spend** shows AI spend by feature, from the spend records on this PC. You can change the daily and monthly caps for research AI and the daily cap for Ask AI and chat. When a cap is reached, research stops making AI requests for the rest of that day or month. Ask me has no cap; its spend is still recorded and shown. **Ask me sending limits** set the seconds between questions, the questions an hour and an alert level for the last hour. They are not spending caps. Past the alert level, a note appears here and on Ask me, and sending carries on.

### Stop or resume sharing

**Sharing** is one switch for every feature that sends your health data to AI. Today that is Ask me with **Use my health data** turned on, and the AI check of lab reports on Blood panels.

- **Stop all sharing now** takes effect from the next request. It lasts through restarts and updates. Features that do not use your health data carry on.
- **Resume sharing…** asks you to type "resume sharing". Earlier sends are not affected.
- If the stop could not be saved, the page says so. The stop then lasts only until the dashboard restarts. Try again, or also switch off **Allow Ask me to use your health data**.
- You can also resume sharing on the Ask me page.

### Receiver

The receiver card shows the address the iPad sends Apple Health exports to. **Show token** shows the upload token so you can copy it to the iPad; hide it when you have copied it. Making a new token or a new certificate from this page is not built yet.

### Updates

There is no update button on the web. The lead prepares and tests each update in the project folder. You, or the lead, then apply it with one command in PowerShell from the project folder:

```powershell
$env:PHI_REV = git rev-parse --short=12 HEAD; $env:APT_REFRESH = "$env:PHI_REV-$(Get-Date -Format yyyyMMdd)"; $env:PHI_CHECKOUT = (Get-Location).Path; docker compose --env-file "$env:LOCALAPPDATA\PersonalHealth\platform.env" -f compose.platform.yaml up -d --build --wait
```

Use this line rather than the shorter one shown on the System page, which leaves out `PHI_CHECKOUT`.

The command rebuilds the images. The set-up check then makes a backup before anything changes and applies any database updates. The previous build stays available to go back to; going back is a lead step. The weekly update check that feeds the **Updates** card (new base images, security advisories, new Qdrant releases) is not built yet, so the card has no findings to show.

## Health stats

Open [Health stats](http://127.0.0.1:3110/health) from the left menu. It counts and charts the records already on this PC. Nothing on the page is sent anywhere.

- **Your data at a glance** counts your documents, results and other records. **Documents by year** uses the date printed on each document. A document without one is counted as Date not set.
- **Result trends** shows each test over time. Each result is placed against the range printed on its own report. No other range is used.
- **Activity** charts your Apple Health totals over 12 weeks or 12 months. A missing day is never counted as zero.
- **Planned and recorded training, by week** puts the weekly plan from your Profile beside the Apple workouts recorded each week. **Heart-rate zone time** appears only if you saved heart-rate zones. Zones are never worked out for you.
- **AI and data sent from this PC** shows what Ask AI and the research chat sent, and what it cost. It also lists report pages sent for a lab cross-check; their cost is not recorded. No question text is kept, so none is shown. Ask me questions that used your records are listed in their own **Ask me sends** card.

## Blood panels: results and next exams

[Blood panels](http://127.0.0.1:3110/panels) has two tabs: **All tests by panel**, then **Plan next exams**. The app does not decide when a test is due. When to test is your clinician's decision. [Design](architecture/PANEL_EXAM_PLANNING.md)

### All tests by panel

Every saved result, grouped by panel. Each test row shows:

- the last sample: the value as printed, its unit and date, and its check label, "You verified" or "Machine-checked: two readings agreed";
- the range printed on that report, where the value sits against it, and any flag the report printed. No other range is used;
- the next date and where it comes from;
- a small trend chart.

Missing, zero, worded and out-of-range values look different. **Details** opens the test's history, its plan, the medicine dates you entered, and more.

**History and change** lists every sample, newest first. Each shows the change from the previous sample, and the test shows the change since the first sample, as a number and a percentage. Only plain numbers in the same unit are compared. Values are never converted, and the page says which samples it left out. When two reports printed different ranges, the page says so. Change figures are differences between printed numbers. They do not say whether a change matters; that is for your clinician.

### Choose a next date

In **Details**, under **Plan**, choose one:

- **Type your own interval**: a whole number, up to 730 days, 104 weeks, 60 months or 5 years. It counts from your newest saved sample.
- **Use this interval…** from the list of intervals mentioned in publications (below).
- **Type a date**: today or later, up to 5 years ahead.
- **No next date for this test**.

**Remove my plan** goes back to what a test request gives, or to no date. Nothing is pre-filled or picked for you. Without your own plan, the next date comes from the interval printed on your newest test request. It is shown with that request's title, date, page and the phrase as printed. A test in a panel can follow the panel's plan.

A date that has gone by shows a plain "Date passed" tag beside it, and nothing more.

### Intervals mentioned in publications

Under **Plan**, **Intervals mentioned in publications (found by AI)** opens a list for that test. Each entry is quoted word for word from a publication in the research library on this PC, with its citation. Each is labelled as found by AI and not checked by a person. A quote describes the people the authors studied, who may differ from you. It is not a recommendation, and an empty list does not mean no guidance exists. Choosing one opens a dialog. For a range, such as 3 to 6 months, you type the number yourself. If that publication is later marked retracted, the page says so; your interval does not change.

The search for these mentions uses AI and is off by default. When on, it runs with the daily research update, within the research spending caps and its own daily limit ($0.50 by default). It is turned on in the research settings (`ai.intervals` in `research.json`). The System page has no switch for it yet. **Test interval search** under Jobs runs it on demand. While the search is off, only its trial run works.

### Plan next exams

The second tab lists:

- **Tests with a next date**, in date order, each with its source;
- **From your test requests**, with **Mark complete** and **Reopen**;
- **Questions for your clinician**, which you add yourself;
- **Calendar**: **Download the health calendar file** holds these next dates and your appointment reminder. Your calendar keeps the copy you imported, so download it again after you save a result or change a plan;
- **Appointment reminder**, for the date and interval agreed with your clinician.

Medical records still shows its older Plan next exams card in this build.

### New results

A result joins the history as soon as it is saved: approved by you in Medical records, typed in by you, or saved as machine-checked by an import. Values still waiting for your review show as one line, such as "1 value dated … is waiting for your review in Medical records", without the number. When a newer sample is saved, the next date moves on from it by itself. Deleting that sample undoes this. A date you typed stops being used once a sample dated after the day you typed it is saved. The page reloads its results when you come back to its tab.

### Import a report and the AI check

Under **Import a lab report**, **Import report** saves the PDF and reads it on this PC. **Check with AI and import** also sends the page images to an AI model through OpenRouter for a second reading. It asks first. Your answer also covers other reports you check with the same model until you reload or leave the page. **Sent off this PC** lists every send. While sharing is stopped, the check sends nothing.

- Values where both readings agree, with the same collection date, are saved as machine-checked.
- Everything else waits for your review in Medical records.
- Values only the AI model found wait there as drafts. None is saved unless you approve it.

**Machine-checked** means two separate readings of the page gave the same value and unit, and the same collection date. You have not checked it. Both readings can misread the same line, so check the original if a value matters to you.

### Scanned reports

In containers, scanned PDFs are read with Tesseract OCR on this PC. A Tesseract reading is never offered as a value and never fills in a form. It is only one of the two readings in the AI check. A value is saved as machine-checked only when both readings give the same test, value, unit, printed range, printed flag and collection date. Every other row is listed for you to enter by hand from the report. Run the AI check before you type values, so a result is not saved twice.

This mode is not on yet. The containers start with scanned-PDF reading switched off until a test on synthetic scans passes. [OCR agreement design](architecture/OCR_AGREEMENT.md) Until then, type a scanned report's values by hand; the AI check can still offer AI drafts for you to review. With the Windows sign-in tasks, scanned reports are read with Windows OCR as before.

### Enter a result by hand

In [Medical records](http://127.0.0.1:3110/records), under **Lab results**, use **Add a lab result**. Enter the value and the reference range exactly as printed on your report.

## Medicines, supplements and notes

[Medicines](http://127.0.0.1:3110/medicines) is a list you keep yourself. Choose **Add** and copy the name, amount and schedule as written on your prescription. Dates, notes and **Log a dose** are optional. The app does not look anything up, check interactions or suggest changes. Nothing comes from Apple Health Medications. **Print list** prints the current list, or the current list plus items stopped in the last 12 months. Your browser's print dialog can save it as a PDF.

Your medicines list is never sent to an AI model. Ask AI and the research chat use the names only on this PC, to block a question that names a listed medicine next to a number. On [Blood panels](http://127.0.0.1:3110/panels), open a test to see **Medicines in this period** under its chart. It shows the dates you entered, for reference only. The chart does not link a medicine to a result.

[Timeline](http://127.0.0.1:3110/timeline) lists lab reports, documents, workouts, the medicine dates you entered and your own notes, by day, newest first. Use **Add a note** to keep a journal entry with a date, an optional time and up to 8 tags. Notes stay on this PC and are never sent anywhere. **Hide note text** hides them on screen. Anything without a date stays in Medical records or Medicines.

## Apple Health vitals

Apple Health uploads now also give **Blood pressure** (under Cardiovascular) and **Sleep stages** (under Sleep). Star them to add them to Overview. Blood pressure, resting heart rate, heart rate variability, VO₂ max, respiratory rate, weight and body fat each have a **History** section for 30, 90 or 365 days. The Sleep stages history covers 30 days.

- A day without a reading is left out. It is never drawn as 0.
- A reading recorded as 0 is marked "Recorded as 0".
- A reading outside the plotted range sits at the chart edge with ▲ or ▼. Plotted ranges are drawing limits, not reference ranges.
- Readings in kPa, lb, grams, minutes or seconds are converted. A reading with a unit the app does not recognise is listed but not drawn. So is a blood pressure whose systolic is not above its diastolic. **Units**, under Data sources, lists the units received.

### Bring in older blood pressure and sleep stages

Uploads received before this update hold these readings only in the stored originals. A one-time command rebuilds them. It refuses to run while the dashboard, the receiver or the mobile backend is running. In PowerShell:

1. Stop the dashboard and the receiver:

   ```powershell
   Stop-ScheduledTask -TaskName 'Personal Health Dashboard'
   Stop-ScheduledTask -TaskName 'Personal Health Receiver'
   ```

2. Go to the project folder and do a dry run. It changes nothing and prints counts only:

   ```powershell
   cd '<project folder>'
   uv run --locked python -m scripts.backfill_apple_vitals
   ```

   If the dashboard uses PostgreSQL storage, add `--storage postgres` and leave the **Personal Health Storage** task running.

3. If the counts look right, run it again with `--apply` to store the records. Running it again later adds nothing new. If it stops part way, run it again to resume.

4. Start the tasks again:

   ```powershell
   Start-ScheduledTask -TaskName 'Personal Health Dashboard'
   Start-ScheduledTask -TaskName 'Personal Health Receiver'
   ```

Exit code 0 means done (or dry run). Exit code 2 means it refused before opening anything. Exit code 1 means the store could not be read or written; any batch already written is whole.

## Research: Ask AI and chat

[Research](http://127.0.0.1:3110/research) searches public research on this PC. Setting up the research store is covered in the [research layer design](architecture/RESEARCH_LAYER.md). Ask AI and the research chat send your typed question to OpenRouter and then to a model provider, so both are off until you turn them on.

To turn them on, open `research-ui.json` in the `storage` folder of your profile folder (`%LOCALAPPDATA%\PersonalHealthSync\storage`). The research set-up wrote it with `"ai": {"enabled": false}`. Change that entry and add a `chat` entry, keeping everything else:

```json
"ai": {"enabled": true},
"chat": {"enabled": true}
```

- The chat works only while `ai` is also on.
- The dashboard reads the file again on the next request. No restart is needed.
- A misspelt or unknown key is refused, not ignored.
- Ask AI and the chat need their own OpenRouter key in `storage\secrets\openrouter-ask-key`, and the price list the daily research job keeps in the research home.

To turn them off again, set `"enabled": false` in `chat`, or in `ai` to stop both.

**Spending limits.** Questions (Ask AI and the chat together) stop at $3 per UTC day and $15 per UTC month. All AI use, including the daily research job, stops at $20 per UTC month. These are the defaults. `ask_daily_usd`, `ask_monthly_usd` and `monthly_usd` in the `ai` entry change them. Each question reserves its largest possible cost first. A question that could pass a limit is not sent.

**Using the chat.**

- Nothing is sent until you choose **Check what will be sent** and then **Send**, for every question.
- When you press Send, this PC checks the question first. If it finds something personal, such as a number with a unit, a date, an age, a name or a test name next to a number, nothing is sent. The check catches common patterns only, so read your question yourself before you send it.
- A question that names a medicine from your list next to a number or a dose word is blocked. This also applies when the name and the number are in different questions of the same conversation. If your list cannot be read, nothing is sent.
- Questions about your own health, or asking for a clinical decision, get a fixed reply. Nothing is sent for them.
- Each answer is drafted by AI from public abstracts, with a citation on every sentence. No person checks it. It is not advice.
- A conversation has at most 8 questions. `"max_turns"` in `chat` can lower this.
- The conversation is not saved, on this PC or in the browser. Reloading or leaving the page ends it, and so does a dashboard restart. This PC keeps only the time, models, cost, question length and the list of papers sent.

The chat never sends your own health records. Sharing them with the chat is not built, and any request that tries is refused. Ask me, below, is the chat that can use your records when you choose.

## Ask me

[Ask me](http://127.0.0.1:3110/askme) is a chat that keeps your conversations. It answers from the research library on this PC and, when you turn it on for a conversation, from your own records. Answers are written by AI, are not checked by a person and are not advice. It does not diagnose, suggest medicine or dose changes, or say when a test is due; your clinician can help with those. [Design](architecture/ASK_ME.md)

Ask me needs PostgreSQL storage, so in practice it works once the system runs in containers. It also needs:

- **Ask me** switched on, under **Ask me** on the System page;
- the OpenRouter key for questions, under **OpenRouter keys**. Ask AI and the research chat use the same key;
- the research library.

While Ask me is switched off, saved conversations can still be read and deleted, and nothing is sent.

### Conversations

Choose **New conversation**, then type a question of up to 1,000 characters. Enter sends; Shift+Enter starts a new line. Use **Rename**, **Delete…** or **Delete all…** in the list.

Conversations are saved encrypted on this PC and are included in backups. Deleting removes the questions, the answers and the record of exactly what was sent. A log of when your data was sent to AI, with categories and counts only, is kept. Copies stay in older backups until those are removed: 7 daily and 4 weekly backups, and backups made by hand until you remove them. A restore does not bring back a conversation you deleted.

### Use my health data

Each conversation starts with **Use my health data** off. Questions are then sent to OpenRouter without your records. A check on this PC tries to stop questions that hold personal health details, yours or someone else's; it can miss some. A question about your own records is not sent, and the page says why.

To use your records:

1. Allow it once. Choose **Allow Ask me to use your health data…** on Ask me, or switch it on under **Ask me** on the System page. The dialog lists what each question can send. Allowing it only makes the switch available. Nothing is sent until you turn it on in a conversation.
2. In a conversation, turn on **Use my health data** and choose the categories under **Data this conversation may use**. **Turn off** stops it for that conversation.

| Category | What a question can send |
|---|---|
| Blood results | Blood results. Age and sex are added only if **Include age and sex** is ticked. |
| Activity and sleep | Apple Health activity, sleep, heart rate, blood pressure, body measurements and workouts |
| Medicines and notes | Medicines, logged doses and journal notes |
| Profile and documents | Profile (age, sex, height, weight, daily goals and training plan) and document text |

Only the parts of your records that match the question are sent. Up to 4 earlier questions of the conversation, and their answers, go with it. Your question is sent exactly as you typed it.

- Records are sent only through fields chosen for each category. These fields do not include your name, date of birth, location, document titles or file names.
- Before sending, this PC searches the question, notes, document text and earlier questions for your name and location as saved in your profile, your date of birth, your document titles and file names, and the names of your Apple Health devices and sources. It also looks for common patterns, such as email addresses and phone or ID numbers. A match in your question stops the send. In notes and document text a match is replaced with "[removed]", and an item that still matches is held back. Unless your profile has both your name and your date of birth, notes and document text are not sent at all.
- The search finds these words as they are saved. A misspelling, a nickname, or an address not saved in your profile can still be sent. Names of other people can still be sent.
- With **Use my health data** off, your question is checked for the common patterns only, so a name you type is not stopped.
- The consent text mentions a **Never send these words** list. This build has no place on the page to edit it.
- Each question goes to OpenRouter and then to a model provider with a zero-data-retention policy. If the answer comes back from a provider or model that cannot be confirmed as the one asked for, the answer is not used, and the Health page records that send. This PC cannot verify the providers' policies. A failed send may be tried again, up to 3 attempts in all, possibly with another provider.
- What was already sent cannot be recalled.

### Previews and what was sent

When **Use my health data** is on and **Show what will be sent before each question** is ticked, nothing goes until you have seen it. The preview shows what will be sent to OpenRouter: your question, the records and the earlier questions and answers exactly as they will go, what was held back and why, the titles of the papers, and the most each attempt can cost (up to 3 attempts). Then choose **Send**, **Send without my data** or **Cancel**.

Each answer is labelled, for example "AI-written answer from your records and 3 public papers. Not checked by a person. Not advice." It has two parts. **Your records say** is an AI-written summary of the records sent, which you should check against them. The records are listed below it as sent, with their dates; blood results also show the date of the report they came from, or that you entered them. **Research says** cites public papers. Ranges and flags come only from your own reports. **Sent with this question**, under each answer, lists what was sent; **Show exact text** shows it word for word.

### When nothing is sent

Sometimes nothing goes off the PC, and the page says so. A saved reply of this kind starts "Nothing was sent." or says the question was not sent. This happens when:

- no paper in the research library matches the question closely enough and none of your records could be sent with it;
- **Use my health data** is off and the question is about your own records;
- a check on this PC finds something that should not leave it, such as an identifier;
- sharing is stopped and the conversation uses your health data.

Questions that ask for a diagnosis, or for a decision about medicines, doses, treatment or test timing, get a fixed "Not answered." reply instead of an answer. Most are caught on this PC and nothing is sent. Some are recognised only by the model after the question was sent, and the page then says it was sent.

### Cost

Ask me has no spending cap in the app. It does not count against the research caps. The page shows Ask me spend for today and this month, and the most one question can cost for each attempt. The only spending limit is the one you set on your key at OpenRouter, so set one there. The sending limits under **Spend** on the System page set how often questions can be sent. When you reach one, sending pauses until the limit allows the next question; the page shows how long.

### Sharing stop

**Stop all sharing now** on the System page stops every conversation that uses your health data. To send again, turn **Use my health data** off for that conversation, or choose **Resume sharing…** and type "resume sharing". Conversations without your health data carry on.

The Health page lists Ask me questions asked with **Use my health data** on, newest first, in its **Ask me sends** card: when, the kinds of records and how many, who served it, attempts, cost and how it ended. It never shows question text or values. Questions asked with it off are not listed there; their text still goes to OpenRouter. **Sent with this question**, under each answer, shows exactly what was sent.

## Nutrition and calendar

[Nutrition](http://127.0.0.1:3110/nutrition) plans meals from a local food library and offers a calendar file. It uses no AI and sends nothing off this PC. [Design](architecture/NUTRITION_AND_CALENDAR.md)

### Build the food library

Do this once, and again when you want a newer build. The dashboard finds the library only through `research_home` in `<profile>\storage\research-ui.json`. The research set-up writes it, by default `%LOCALAPPDATA%\PersonalHealthResearch`. Build into that same folder. Without `research-ui.json` the page says the library is not built. From the project folder in PowerShell:

```powershell
uv run --locked python -m scripts.food_library build --home '<research home>'
```

- It downloads the public data files over HTTPS: five Australian Food Composition Database (AFCD) Release 3 workbooks and two USDA FoodData Central zip files (SR Legacy and Foundation Foods).
- It checks each file's size and SHA-256 against the pins in `src/api/nutrition_sources.json` and refuses a mismatch.
- It writes `foods\foods-<build>.sqlite3` and a `.sha256` file into the research home. It never overwrites a build. The dashboard uses the newest one.
- To build offline, download the files yourself, put them in one folder and add `--inputs '<folder>'`. The file names and addresses are in `src/api/nutrition_sources.json`.
- Exit code 0 means built, 1 refused (nothing written), 2 a mistake in the command.

The library holds public data only. AFCD data is © Food Standards Australia New Zealand and is used for local personal use under the FSANZ Data User Licence Agreement. USDA FoodData Central is public domain (CC0 1.0). Every meal plan shows the attribution. Do not share or publish the built file: the AFCD licence sets conditions for that which this app does not meet. [Sources and licences](research/nutrition-sources.md)

### Plan meals

Work down the page:

1. **Food entries and meal times.** Choose allergies, intolerances, eating pattern, excluded foods and groups, and your meal times. Only the listed allergens are checked, and cross-contact is not. Allergens are inferred from each food's generic name and group in the source database, not from the label of the product you buy. This is not a guarantee; check labels. Answer the question about medicines or a condition; the app never asks for their names.
2. **Bounds and targets.** Check the bounds shown. Add any your clinician gave you under **Bounds from your clinician**.
3. **Enter targets** and save. Targets are checked against the bounds. An energy target cannot be below the energy floor, your recorded average resting energy use. Each save adds a version. **Target history** compares versions.
4. **Meal plan.** Pick a week, add foods and choose **Save plan**. **Solve** sets the amounts against your saved targets. **Accept plan** works after a solve that passed.

If you answered Yes to the medicines question, or have a current medicine listed, tick "I have discussed, or will discuss, these with my clinician" before you accept. If a later change to your food entries no longer fits an open plan, the plan needs review and must be edited before it can be accepted. A nutrient the source does not give shows as missing, never as 0.

AI meal plans and AI-proposed targets are not built. When they are, they will ship switched off and need your own separate risk acceptance before they can be turned on.

### Calendar

Under **Calendar**, **Download calendar file** gives one file with your accepted meals, planned training sessions, recorded workouts and test reminders. It never includes medicines or notes. **Detail in event titles** starts at Minimal, which shows generic titles only.

A calendar app on this PC can subscribe instead. Copy the subscription address shown on the page: it ends with `?timezone=` and your time zone, so event times come out in your local time.

> "A subscribed calendar copies these events into the calendar app, its backups and any account it syncs to. Even 'Meal' and 'Training session' reveal your routine. Some desktop calendar apps, including some versions of Outlook, may fetch subscribed calendars through their own online service rather than from this PC. Such an app either cannot reach this address or keeps a copy in that service. Importing the downloaded file copies the events in the same way into the calendar you import it into and any account it syncs to. Use the download instead of a subscription if you are unsure whether your app fetches from this PC."

A subscription for the iPad or iPhone over your home network is not built. It needs a new decision and a security review.

## Updating the database

You only see "The database needs an update" if the dashboard uses the PostgreSQL storage option (`--storage postgres`). The default storage is SQLite, which never shows this message. It appears after an update to the app needs a newer database layout. The dashboard never changes the database itself, so you run one command. [Storage design](architecture/LOCAL_STORAGE.md)

Docker Desktop must be running. Leave the **Personal Health Storage** task running; the command needs the database. In PowerShell:

1. Stop the dashboard and the receiver:

   ```powershell
   Stop-ScheduledTask -TaskName 'Personal Health Dashboard'
   Stop-ScheduledTask -TaskName 'Personal Health Receiver'
   ```

2. Go to the project folder and update the database:

   ```powershell
   cd '<project folder>'
   uv run --locked python -m src.api.localdb.migrate apply
   ```

   First it makes an encrypted backup. The file is named `pre-migration-phi-local-<UTC time>-v<version>.pgdump.enc`, with a manifest beside it. It goes to the backup folder chosen at storage set-up, by default `backups` in your profile folder (`%LOCALAPPDATA%\PersonalHealthSync`). Scheduled clean-ups never delete it. If the backup cannot be made, nothing is changed. Then it applies each update in turn and ends with `schema at <version>`. Do not add `--no-backup`.

3. Start them again:

   ```powershell
   Start-ScheduledTask -TaskName 'Personal Health Dashboard'
   Start-ScheduledTask -TaskName 'Personal Health Receiver'
   ```

4. Reload the dashboard page.

To see what is waiting before you start, run `uv run --locked python -m src.api.localdb.migrate status`. It changes nothing.

### What this update adds

Step 2 applies three new updates in one run:

- `0009_health_record_extensions`: medicines and supplements, the journal and training plan versions.
- `0010_printed_flag`: the flag a lab report printed after a result's range.
- `0011_planning`: nutrition planning and the calendar.

### The research database

If you set up the research store, it has two updates of its own: `0005_retention` and `0006_chat`. Apply them in step 2, while both tasks are still stopped. This database has no automatic backup, so take one first, then apply with `--no-backup`. This is the only place to use that option. In the project folder:

```powershell
uv run --locked python -m scripts.local_storage backup
uv run --locked python -m src.api.localdb.migrate apply --schema research --database-url-file "$env:LOCALAPPDATA\PersonalHealthResearch\secrets\research-migrator-url" --no-backup
```

The backup covers both databases. If your research home is not the default folder, add `--research-home '<research home>'` to the backup and use that folder in the file path. To see what is waiting, run the same `migrate` command with `status` instead of `apply` and without `--no-backup`.

### Clearing medicines, notes or nutrition plans

With PostgreSQL storage, a full reset keeps what you typed in yourself, because it cannot be imported again. To clear one of these on purpose, use `--only`:

```powershell
uv run --locked python -m scripts.local_storage reset --only medicines
```

Use `journal` for notes or `planning` for nutrition planning instead of `medicines`. Without `--apply` it is a dry run that shows what would be removed. With `--apply` it asks you to type a confirmation phrase, takes a reset backup first, and refuses while the dashboard or the receiver is running.

### If the command fails

Keep both tasks stopped. Keep the backup file. The output says what happened; it never shows your data.

- Exit code 4 (`refused`) or 3 (`drift`, `gap` or `invalid`): nothing was changed.
- Exit code 1: the database could not be reached, or an update failed. A failed update is undone, and the database stays at the version the output names.

To check that the backup is intact, run `uv run --locked python -m scripts.local_storage verify`. To test that it restores, run `uv run --locked python -m scripts.local_storage restore --drill`. This restores a copy into a separate scratch database, checks it and removes it. Both use the newest backup unless you name a file. Replacing your live database from a backup is not a command. It is a manual step in the [restore runbook](architecture/LOCAL_STORAGE.md#62-restore-drill). Get help before doing it.

## Synthetic development workspace

The owner workspace imports synthetic insole and wearable captures. It also keeps
revisioned synthetic diaries, training annotations, lab documents, rehab entries and
imaging records, with daily and weekly summaries. Verified synthetic lab observations
and imaging references can be selected for a local FHIR export. Use only synthetic
fixtures. [Candidate scope and recovery](project/SYNTHETIC_WORKSPACE_CANDIDATE.md)

## Run locally on Windows

Use Docker Desktop with Linux containers, Compose and Python. Keep the settings home on an encrypted drive and outside the checkout. From the repository root in PowerShell:

```powershell
$insoleHome = Join-Path $env:LOCALAPPDATA 'PersonalHealthInsole'
$insoleSettings = Join-Path $insoleHome 'compose.env'
python -B scripts/create_local_settings.py --home $insoleHome
docker compose --env-file $insoleSettings -p personal-health build api web
docker compose --env-file $insoleSettings -p personal-health up -d --wait db
docker compose --env-file $insoleSettings -p personal-health run --rm maintenance python -m api.recovery init-ledger
docker compose --env-file $insoleSettings -p personal-health up -d --wait api web
```

Open [http://127.0.0.1:3000](http://127.0.0.1:3000) and unlock with the contents of `secrets/owner-token` under the settings home. The dashboard opens to the past seven days in your browser's time zone. Select **Insole** to import [the golden capture](../tests/fixtures/golden-insole.json). Left frame 2 should be marked missing. Keep the session UUID to reopen it later. The token stays in UI memory until lock or reload.

Select **Wearables** to import a synthetic [Apple Health XML](../tests/fixtures/wearable-apple.xml),
[ZIP](../tests/fixtures/wearable-apple.zip), [FIT](../tests/fixtures/wearable-garmin.fit),
[TCX](../tests/fixtures/wearable-workout.tcx), [GPX](../tests/fixtures/wearable-route.gpx)
or [scoped CSV](../tests/fixtures/wearable-samples.csv). The workspace shows the
available observations and their timestamp and unit provenance. Use the UUID to
reopen an import. **Labs** and **Imaging** provide authenticated example imports.

Before upgrading a workspace, take an encrypted backup and retain the current
deletion ledger and head. The current runtime reads compatible earlier backups
and writes v3 archives when workspace record history is present. [Recovery runbook](security/RECOVERY.md)

Stop the stack with `docker compose --env-file $insoleSettings -p personal-health down`. This preserves active data. Reuse the settings file and start with `up -d --wait` on later sessions. Real health data, external connectors and AI remain out of scope for this slice.


## Verify the slice

```powershell
uv sync --locked
uv run --locked ruff check src tests scripts/create_local_settings.py scripts/verify_slice.py
uv run --locked pytest -q
npm --prefix src/web ci
npm --prefix src/web run lint
npm --prefix src/web exec -- playwright install chromium
python -B scripts/verify_slice.py --browser
```

The verifier creates isolated Compose projects and removes their containers after testing. It checks import, replay, export, authorization and restoration across deletion. Docker and a loopback port are required. For operator recovery, see the [backup and restore runbook](security/RECOVERY.md).
