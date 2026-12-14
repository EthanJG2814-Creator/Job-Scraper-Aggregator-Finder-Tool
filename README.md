![Preview of the job search website](images/job-search-preview.png)
![Preview of the job stats](images/Job-stats-prev.png)


# Introduction 

Job searching can be time-consuming, especially when relevant openings are
scattered across many company career pages and job boards. This project brings
job postings from several hiring platforms together in one searchable database,
so you can explore opportunities without checking every site individually.

The scraper collects postings from supported applicant-tracking systems,
including Ashby, BambooHR, Greenhouse, iCIMS, Lever, and Workday. It stores
details such as job title, company, description, remote status, employment
type, compensation when available, posting date, and job URL. The database
helps avoid adding the same posting more than once and records when a posting
was last seen by the scraper.

The included website lets you search postings by job title and by words in the
description, review job details, and sort results by publication or scan date.
The collected data can also support further analysis, such as exploring
compensation or identifying postings that have remained active for an unusually
long time. These are potential uses of the data, not currently automated
features of the website.

This project is still in development. The latest GitHub release may include a
database containing more than 1.1 million previously collected postings, so
you can start exploring existing results without waiting for a full scrape.

# How the scraper works

## Company configuration

The files in `Jobs/companies/` contain the company slugs used to locate each
employer's job board on a supported applicant-tracking system (ATS). A slug is
the identifier the ATS uses for a company's board; the scraper combines it
with that platform's API or site URL to retrieve listings. The company lists
are JSON data, separate from the scraper code, so the set of configured
companies can be maintained independently.

## Collection and normalization

Each ATS has its own response format and retrieval method. The scraper modules
convert the data they receive into a common job record before writing it to
SQLite. Depending on the information an ATS provides, a record can include the
company, title, description, remote status, publication date, employment type,
job URL, compensation summary, and the time it was last scanned. Some fields
may be missing or unavailable for particular platforms.

Ashby, Lever, Greenhouse, and BambooHR retrieve listings from their platform
endpoints, process multiple company slugs concurrently, and collect the
resulting records for batch database writes. BambooHR also makes detail
requests for individual listings so it can retrieve the full posting
information. iCIMS follows a different path: it discovers job URLs through
company sitemaps and fetches each posting page for its description and locations.
For sitemap URLs, iCIMS removes a leading `careers-`, `jobs-`, or `job-` from
the configured slug before trying the `careers-` and `jobs-` hosts. The
original slug remains the company identifier in the database.
Completed iCIMS companies are saved in batches of 25, so a later failure does
not roll back earlier saved batches. Duplicate posting URLs in a batch share
their collected raw locations; conflicting vendor IDs are logged as an error.

The Workday implementation is separate because its listings are paginated and
its endpoints may rate-limit requests. It retrieves pages for each company,
fetches details for previously unseen postings, and writes completed page
batches as it goes. This bounds how much job-description data needs to remain
in memory at once. Requests use per-host adaptive rate limiters plus a shared
aggregate limiter across listing API and job-page requests; HTTP 429 responses
slow the affected host and trigger request retries. The aggregate limiter also
slows when several different hosts return 429s close together.
A previous 404 or 410 does not permanently exclude a slug; only a successful
latest scrape today skips it on a normal rerun.
The default runner
launches `Jobs.workday_alt` after all iCIMS chunks finish. This variant first
tries to parse job details from the public Workday job page's JSON-LD data and
falls back to the Workday detail API when page data is unavailable or needs
additional location details. If the API fails but the page is usable, the job
is saved and its incomplete locations are logged; use `--backfill-locations`
on a subsequent run to retry them.

## Database and duplicate handling

The local SQLite database is stored at `The_Database/job_data.db`. Its schema
has three core tables. The schema below reflects
`The_Database/sql_code/Table_Create.sql`.

### `companies` — configured employer boards

| Column | SQLite type | Rules | Description |
|---|---|---|---|
| `company_id` | `INTEGER` | Primary key | Internal identifier for a company. |
| `slug_name` | `TEXT` | Required; unique | Company slug used to identify its board on an ATS platform. |
| `created_at` | `TEXT` | Required; defaults to `CURRENT_TIMESTAMP` | Time the company row was created. |

### `sources` — scrape history

Each row records a scraper's result for one company and ATS. A company can have
many source rows over time, forming a history of scrape attempts.

| Column | SQLite type | Rules | Description |
|---|---|---|---|
| `source_id` | `INTEGER` | Primary key; included in `UNIQUE(source_id, company_id)` | Identifier for this scrape record. |
| `company_id` | `INTEGER` | Required; foreign key to `companies.company_id` | Company whose board was checked. Updates to the company ID cascade; deleting a referenced company is restricted. |
| `ats_vendor` | `TEXT` | Optional | ATS platform used for this scrape, such as Workday or Greenhouse. |
| `status` | `TEXT` | Optional | Outcome reported by the scraper, such as `success`, `fail`, `empty`, or `partial`. |
| `job_count` | `INTEGER` | Optional | Number of postings the scraper reported for this company. |
| `error` | `TEXT` | Optional | Error code or summary recorded when the scrape did not complete normally. |
| `created_at` | `TEXT` | Required; defaults to `CURRENT_TIMESTAMP` | Time the scrape-history row was created. |

### `job_postings` — collected job records

| Column | SQLite type | Rules | Description |
|---|---|---|---|
| `job_posting_id` | `INTEGER` | Primary key; auto-incrementing | Database identifier for the posting. |
| `company_id` | `INTEGER` | Required; foreign key to `companies.company_id` | Company associated with the posting. Updates to the company ID cascade; deleting a referenced company is restricted. |
| `job_title` | `TEXT` | Required | Posting title. |
| `job_remote` | `BOOLEAN` | Optional | Remote-work indicator when provided by the source. SQLite stores booleans using its integer representation. |
| `job_description` | `TEXT` | Required | Description text extracted from the posting. |
| `published_date` | `TEXT` | Optional | Publication date supplied or derived from the ATS. |
| `employment_type` | `TEXT` | Optional | Employment type or worker classification, when available. |
| `job_url` | `TEXT` | Optional; unique when non-NULL | Posting URL. The scraper uses this value to identify repeat sightings of a job. |
| `compensation_summary` | `TEXT` | Optional | Compensation information when available. |
| `last_scanned` | `DATE` | Optional | Most recent time the scraper saw this posting. This is a scan timestamp, not a guaranteed expiration or active-status field. |

### `job_posting_metadata` — degrees mentioned by each posting

One row per parsed posting, filled by `Resume_Matcher/degree_parser.py`. A
posting with no row has not been parsed yet.

| Column | SQLite type | Rules | Description |
|---|---|---|---|
| `job_posting_id` | `INTEGER` | Primary key; foreign key to `job_postings.job_posting_id` (deleting a posting deletes its row) | The parsed posting. |
| `mentions_high_school`, `mentions_associate`, `mentions_bachelors`, `mentions_masters`, `mentions_doctorate` | `INTEGER` | Required; `1` if the description mentions that degree, otherwise `0` | Mention flags. They say nothing about whether the degree is required or preferred. |
| `parsed_at` | `TEXT` | Required; defaults to the current timestamp | When the description was parsed. |

### Relationships and constraints

```text
companies.company_id  1 ───────<  sources.company_id
companies.company_id  1 ───────<  job_postings.company_id
```

Company slugs and non-NULL job URLs are unique. The `sources` table also
declares a composite `UNIQUE(source_id, company_id)` constraint; since
`source_id` is already its primary key, this does not allow duplicate source
IDs. Foreign keys prevent deleting a company while source-history or
job-posting rows still reference it. The database schema does not define a
fixed allowed-value list for `status` or `ats_vendor`; those values are
supplied by the scraper code.

The posting URL is the deduplication key. When a URL is first encountered, the
scraper inserts a job row. If the same URL is encountered again, the database
keeps the existing job details and updates `last_scanned` to the latest scan
time. This timestamp indicates when the scraper last saw the listing; it is
not, by itself, proof that a posting is still accepting applications. Likewise,
the scraper does not currently delete or automatically hide postings that it
no longer finds.

Most scraper modules batch listing results and scrape logs for database writes.
The Workday module writes page-sized batches to keep memory use bounded.
Database writes are performed through the shared connection code, which uses
SQLite transactions and falls back to row-by-row insertion if a job batch
fails.

## Run order and existing data

When you run `Main.py`, it first creates the database directory if needed and
executes `The_Database/sql_code/Table_Create.sql`. The schema uses
`CREATE TABLE IF NOT EXISTS`, so this initializes a new database without
replacing existing tables or their contents. It then runs Ashby, Lever,
Greenhouse, and BambooHR in sequence, processes iCIMS company slugs in parallel
chunks, and runs Workday after iCIMS completes. iCIMS chunks fetch in parallel
but take turns saving batches to avoid competing SQLite writers. If a scraper process fails, the
remaining modules are not started. After all scrapers finish successfully,
`Main.py` runs the location parser for all supported vendors to clean newly
collected locations. The [GeoNames](https://download.geonames.org/export/dump/)
`cities15000.txt` file must be available in `Jobs/Locations/`;
a parser failure makes the overall run fail. The parser can also be run
separately using the command below.

Next, `Main.py` runs the degree parser (`python -m Resume_Matcher.degree_parser`),
which fills `job_posting_metadata` for postings that do not have a row yet.
A failure there never fails the scrape; skip it with `--skip-degrees`. Run the
command directly to backfill an existing database, or add `--rebuild` to
re-parse every posting after changing the patterns.

You can optionally begin with `job_data.db` from a GitHub release to search
previously collected postings without waiting for a full scrape. Without a
release database, the program creates an empty database and tables, then
populates them as the configured scrapers run.

### ATS vendor locations

The scrapers extract job locations from Greenhouse, Ashby, Lever, BambooHR,
iCIMS, and Workday, including multiple locations when available. They collect
location information from each vendor's job listings or detail pages and save
it in the database linked to each posting. A parser then uses geographic rules
and an offline GeoNames city database to clean the locations for search filters.

# Get started in VS Code

1. Clone the repository:

   ```bash
   git clone https://github.com/EthanJG2814-Creator/Job-Scraper-Aggregator-Finder-Tool.git
   ```

2. In VS Code, select **File > Open Folder...** and open the cloned
   `Job-Scraper-Aggregator-Finder-Tool` folder. Open the integrated terminal
   with **Terminal > New Terminal**.

3. (Optional) Download the database ZIP from the repository's **Releases** page
   and extract `job-database-YYYY-MM-DD.db` into the `The_Database` folder. Make sure you rename it to `job_data.db` before you run the code. Keep a    backup before replacing an existing database.

4. In the VS Code terminal, create a virtual environment:

   ```bash
   python -m venv .venv
   ```

   Then open the Command Palette with **Ctrl+Shift+P** (Windows/Linux) or
   **Cmd+Shift+P** (macOS), run **Python: Select Interpreter**, and select the
   interpreter inside the `.venv` folder. If prompted, allow VS Code to reload
   the terminal so the environment is activated.

5. Install the dependencies in the VS Code terminal:

   ```bash
   python -m pip install -r requirements.txt
   ```

## Run the scraper and website

6. Start the scraper from the VS Code terminal:

   ```bash
   python Main.py
   ```

   The initial scrape can take a while. Keep this terminal open while the
   scraper runs. It adds new postings and updates records it encounters; it
   does not remove postings that are no longer listed on a job board.

7. After the scraper reports that the database has been initialized, open a
   second VS Code terminal and start the website. You can browse while the
   scraper continues running:

   ```bash
   python website/app.py
   ```

   Then open <http://127.0.0.1:5000/> in your browser. Stop the website with
   `Ctrl+C` when you are finished.

# How the website works

Use the top bar to switch between the website's pages. Job Searcher and Job
Analyst read the SQLite database and show only *active* postings, meaning
postings whose `last_scanned` date is within the last 3 days. Older postings
are hidden from the website but kept in the database.

## Profile Creation

Create multiple candidate profiles and manually add, edit, or delete work
experience. Each entry has a job title, optional employer, dates, and
description.

A separate **Projects / activities / volunteering** section holds clubs,
projects, school work, and volunteering. Each entry has a name, an optional
role held, and a required description. Activities are always placed on the Job
Matrix from their description; the role (not the name) also counts as a title
for title similarity.

Each profile also has an education section: the highest degree earned (high
school, associate's, bachelor's, master's, or PhD), a degree title, and lists
of licenses and certifications. Higher degrees imply the lower ones
(a bachelor's holder also holds high school, which earns only half credit when
matching), except that a PhD does not
imply a master's and a bachelor's or higher does not imply an associate's, so
the page asks about those separately. Only the degree levels affect matching
for now; the title, licenses, and certifications are saved for later use.

Profiles are stored locally in `Resume_Matcher/data/profiles.json`, which is
ignored by Git. Back up this file separately if needed. The website has no
sign-in, so anyone with access to the local website or file can view or change
the profiles. Keep the website bound to localhost and protect the computer and
backups appropriately.

## Resume Matcher

Select a saved candidate and choose **Find matches**. Each posting is ranked
by `0.35 × work-experience matrix similarity + 0.35 × activity similarity
+ 0.1 × title cosine similarity + 0.2 × degree score`. If a candidate has
only work experience or only activities, that section takes both 0.35
weights (0.7). The weights are `WORK_WEIGHT`, `ACTIVITY_WEIGHT`,
`TITLE_WEIGHT` and `QUALIFICATION_WEIGHT` in `website/app.py`.

Work experience and activities are each combined with a soft maximum
(`SOFTMAX_TEMPERATURE`): the closest entry counts most, other relevant entries
add a small bonus, and unrelated ones never lower the score. This keeps
candidates with several different directions from being averaged into the
middle. The work-experience similarity is `1 / (1 + distance / scale)` per
entry, as described below.

Activities are compared in the full embedding space rather than as 3D points.
Each activity description is compared with every matrix node, each job title
takes the weighted similarity of its linked nodes, and the result is rescaled
to 0 to 1 between fixed `ACTIVITY_SIMILARITY_FLOOR` and `_CEILING` values, so
a vague activity cannot score as high as a strong match.

The degree score is the share of the candidate's *listed* degrees (the highest
one plus a master's or associate's they confirmed) that the posting mentions.
If it mentions none of them but mentions a lower degree the candidate holds by
implication (such as high school for a bachelor's holder), it earns half
credit. Implied degrees are never counted in the denominator, so mentioning
more levels does not raise the score. It rewards a mention, not a requirement,
and postings without parsed degrees score 0 for this part.

The title component uses the best similarity across the candidate's work
titles and activity roles, using local `all-MiniLM-L6-v2` embeddings. Results
are sorted highest first; untitled postings have no score and appear last.

**Two-step ranking.** Step 1 ranks every posting with the node-level Job Matrix
described above, so all postings with the same title tie on their work and
activity parts. Step 2 then re-scores postings against their own full
descriptions, `WINDOW_SIZE` (200, at the top of `website/app.py`) postings at a
time, starting with the top of step 1. Each description is embedded in full
with the Job Matrix model (no truncation) and replaces only the work-experience
and activity parts: work experience is placed in the 3D matrix from the
posting's embedding and uses the same distance formula, and activities use the
cosine similarity to the activity description rescaled between
`POSTING_ACTIVITY_FLOOR` and `_CEILING`. Title similarity and degrees are
unchanged. Results are re-sorted inside each block only, so the order is exact
within a block but not across blocks, and blocks already shown are never
re-sorted. Duplicate groups stay whole in the block where they first appear.

A block takes about 100 seconds to score on a 24-core CPU (about two postings
per second), so the page shows progress while it waits. Scores are cached per
search (candidate version, location, duplicates option, matrix and title-index
versions), so going back is instant and nothing is computed twice; editing the
candidate or changing the search starts fresh. When a page gets within four
pages of the end of a block, the next block is scored in the background. Jumping
with **Last** scores only the block you land in. Posting embeddings are kept in
memory (up to 30,000) and are lost when the server restarts. `RESUME_MATCHER_EMBED_THREADS`
sets the thread count (default 12). The first search after a restart also spends
about 90 seconds preparing title positions.

Postings from the same company with the same title (typically one per
location) are collapsed into one result. It shows the best score, the combined
locations, and a dropdown listing each posting with its own locations and
link. Tick **Show duplicate job titles** before searching to list every posting
separately.

For each experience, an effectively 100% title cosine match uses the median
3D position of all matching database postings. If none match, the candidate's
full experience description is embedded with the Job Matrix model and placed
using a similarity-weighted average of the nearest matrix points. A description
is required for experiences that need this placement. Postings with a
normalized title already in the matrix use its position; other titles are
estimated from their nearest matrix titles using title embeddings.

For each experience, matrix similarity is `1 / (1 + distance / scale)`, where
distance is the 3D Euclidean distance to that experience's position and scale
is the median distance of matrix points from their coordinate-wise median.
It is 1 at the same point and decreases smoothly with distance. The displayed
matrix score is the average across experiences; the closest experience and
its distance are shown separately. Title cosine can be negative;
the weighted score retains that sign. These are exploratory similarities, not
qualification scores; the 3D layout is an approximation of the original
embedding space.

The search covers the entire job database, including older postings that
Job Searcher hides. An optional location filter uses the same country, state,
and city choices as Job Searcher; postings without a matching parsed location
are excluded when a location is selected.

Before the first search, choose **Build / update title index** and wait for it
to finish. The initial build embeds each distinct title, can take several
minutes, and saves an incremental index under the Git-ignored
`Resume_Matcher/data/` directory. Update the index after new job titles are
added; an incomplete index is reported instead of silently omitting jobs.
The model and index run locally, and profiles are not sent to a model service.

The build and candidate-title encoding need Python with
`sentence-transformers`, `torch`, and the cached model installed. The website
uses `RESUME_MATCHER_PYTHON` if set, otherwise the adjacent
`embedding models/.venv` if present, or its own Python interpreter. To cache
the public model once (using that same interpreter), run:

```bash
python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2', revision='1110a243fdf4706b3f48f1d95db1a4f5529b4d41')"
```

Matrix placement uses `JOB_MATRIX_PYTHON` if set (otherwise the same
interpreter) and the cached `Qwen/Qwen3-Embedding-0.6B` model used to build the
Job Matrix. The matrix must already be built. Only model downloads need
network access; indexing and matching use cached models offline. The title
index is separate from the Job Matrix. Title placements are calculated in
memory on the first search after a website restart or matrix/index update, so
that search can take longer.

**Export jobs.** Enter how many jobs to export (default 200, up to 1,000) and
choose **Export jobs**. The export first scores every block of 200 postings
that contains one of those top results against its full description, so the
exported ranks and weighted scores are final, then adds the jobs to
`career_op/career_op.db` (the `career_op/` folder is ignored by git). That
database is the input for Career Ops. Each row holds the job ID, title,
company, full description, creation date, metadata (ATS, employment type,
degrees mentioned, score parts, duplicate posting IDs), locations, weighted
score, and an empty `ai_evaluation_score` for Career Ops to fill in. Exports
accumulate, and a job is never stored twice: a repeated job ID, URL, or
identical company + title + description is skipped, so no job is evaluated
(and paid for) twice. Code: `Resume_Matcher/career_op_export.py`.

## Job Searcher

- **Location.** Open the Location dropdown and select one or more countries.
  Leave states and cities unchecked to include the whole country. For countries
  with state or province data, select states to narrow the results, then select
  cities within those states if desired; leaving cities unchecked includes all
  locations in that state. Countries without state data offer their cities
  directly. Select Search to apply the choices; Clear filters resets them.
  Results must have a matching resolved location row. Unknown, unparsed and
  unresolved locations are excluded when filtering, as are remote-only rows
  without a country. Postings without location data remain visible when no
  location filter is applied.
- **Job title.** Shows postings whose title contains the text you type. The
  match is case-insensitive and partial, so `analyst` also finds
  `Data Analyst II`. Matching text is highlighted in the results list and in
  the job detail.
- **Search description.** Searches the full job description. Separate several
  terms with commas (for example `python, biomedical engineering`); a posting
  must contain **every** term. Matches are case-insensitive and partial, and
  are highlighted in the description of the selected job.
- **Recent posting.** Limits results by how recently a job was posted: all
  time, today, past 7 days, past 2 weeks, or past month. The posting date is
  `published_date`; if a posting has none, the database `created_at` date is
  used instead when that column exists. Postings with neither date are excluded
  from every option except all time.
- **Sort.** Orders the results:
  - *Mixture* (default): published date (newest day first), then last scanned
    time within the same day. Postings without a published date come last.
  - *Published date*: newest published first.
  - *Last scanned date*: most recently scanned first.
- **Search, Clear and paging.** Press **Search** or `Enter` to apply the
  filters. **×** resets all filters. Results show 25 per page; use the paging
  buttons or type a page number. Select a posting to read its description and
  open its application link.

All filters combine, so a posting must satisfy every one to appear.

## Job Analyst

The analyst page is calculated live from the database, and results are cached
for 5 minutes, so the first load can take several seconds.

- **ATS vendor share (pie chart).** The percentage of active postings held by
  each ATS vendor, with the posting count for each. Each company is assigned to
  its most recent source record.
- **Postings published per day (line chart).** One line per vendor showing how
  many postings were published each day. It starts at the oldest date in the
  `sources` table and ends today, so it grows longer as new data is collected.
  Hover over a point to see the exact value. Days where every vendor has zero
  postings are treated as unlogged and left out.
- **Daily postings table.** The numbers behind the chart: one row per day
  (newest first) with a column per vendor, a daily total, and a totals row.
- **Daily posting statistics.** For each vendor and for all vendors combined:
  total postings, share of all postings, average per day, median, sample
  standard deviation, coefficient of variation (CV: standard deviation divided
  by the average, which lets vendors of different sizes be compared), and the
  peak and lowest days. Only logged days are included.

## Job Matrix

The Job Matrix page (`/matrix`) measures "career distance" between two jobs.
Each job is a normalised job title; its connections come from the similarity of
the embeddings of the titles' job descriptions. Pick a start and a destination
(search by title or click a point in the 3D view) to get two routes:

- **Closest route** – the smallest total change in skills, using many small
  steps between very similar jobs. Its summed distance is the career distance.
- **Fewest jobs** – the fewest job changes, even if each leap is bigger.

**Only postings with a country are used.** Postings without a location are
ignored everywhere in the matrix. A title becomes a job once it has at least 2
located postings (at most the 25,000 most widely used titles are kept; see
`JOB_MATRIX_MIN_POSTINGS` and `JOB_MATRIX_MAX_NODES`). Titles used by at least 3
companies form the routing network; the rest stay searchable and can be
endpoints, but routes do not pass through them.

**Countries.** The Countries box limits search, the 3D view and routes to jobs
with postings in the chosen countries. Routes are recomputed inside the
selection, so they never pass through a job outside it.

**Keeping it up to date.** The page reads prebuilt files in `Job_Matrix/data/`
(not committed). `python Main.py` refreshes them at the end of a run, after the
location parser (skip with `--skip-matrix`). You can also run it directly:

    python Job_Matrix/job_matrix.py update             # incremental
    python Job_Matrix/job_matrix.py update --full      # recompute layout and families
    python Job_Matrix/job_matrix.py watch --every 30   # update when new located postings appear

An update only embeds titles it has not embedded before (or that have grown
about 3x), using each description in full, so existing jobs keep their
position. Progress is saved as it goes and the run can be stopped and resumed.
New data is published as a new version and switched in at the end; the website
reloads it automatically and an open page refreshes itself.

The update needs the libraries in `Job_Matrix/requirements.txt`, which are too
heavy for the scraper environment. `Main.py` uses the interpreter in
`JOB_MATRIX_PYTHON`, or the `embedding models/.venv` next to this project if it
exists. Embedding runs on the CPU at roughly 1 to 6 titles per second, so the
first catch-up takes hours; later updates only cover new titles.

# Future updates

The following are planned improvements and are not available yet:

1. ~~**Manage inactive postings.** The aggregator currently does not remove old
   or inactive postings from the website. A future update will hide postings
   that are no longer active while preserving them in the database for analysis.~~

2. **Add job categories and filters.** The website does not yet categorize
   postings by location, employment type, career level, or whether a role is
   intended for students. Future work will explore a combination of keyword
   matching and machine learning to classify postings and help users find
   relevant opportunities.

   ~Location classification will require extra care: companies use many
   different formats for locations, and each applicant-tracking system may
   structure location data differently. The goal is to normalize locations
   consistently, including locations around the world. Career-level
   classification (such as entry, intermediate, and senior) will also require
   testing and refinement, since job descriptions and employer labels are not
   always consistent.~

3. **Expand coverage to hospital jobs.** Hospital roles are not currently
   included. A future scraper could collect hospital job listings across the
   United States. This will require adapting to the many different career-site
   platforms and website structures used by hospitals.

4. **Review inactive company listings.** Some companies in the initial dataset
   may have inactive links or outdated company slugs. Future work will improve
   how these companies are identified and determine whether they have moved
   to a new slug or are no longer available.

5. **Add architecture and database diagrams.** The README will include visual
   diagrams showing the planned end-to-end system architecture and the database
   schema, including how the scraper components, ATS platforms, and database
   tables relate to one another.

6. **Detect companies that have changed ATS platforms.** Some company slugs may
   stop working on their configured ATS because the company migrated to a
   different provider while keeping the same slug. A future detection
   mechanism will identify these cases and help route the company to the
   correct ATS scraper. Workday will be excluded from this automatic
   cross-platform detection.

# Disclaimer

This project is a job-search tool, not a comprehensive directory of every
employer or job opening. The database may include companies outside your
country, and some employers may be missing. Some companies post exclusively on
platforms that this project does not currently search, such as LinkedIn,
Glassdoor, or Handshake. As a result, search results may be incomplete or may
not reflect every available opening. Check an employer's official careers page
for the latest information.

# Issues and suggestions

If you find a bug, notice a company or job source that should be included, or
have an idea for improving the project, please open an issue in the repository's
[Issues](https://github.com/EthanJG2814-Creator/Job-Scraper-Aggregator-Finder-Tool/issues)
tab. Include enough detail to help reproduce the problem or understand your
suggestion.

# Acknowledgments

Thank you to [Riley Dorrington](https://github.com/Riley-Dorrington) for the
open-source [Job Board Aggregator project](https://github.com/Riley-Dorrington/job-board-aggregator).
It helped me understand parts of the project architecture, and I used its
company slug data as a reference when assembling the company lists for this
scraper. The scraping architecture and implementation in this project were
developed independently; I referred to Riley's project for guidance when I
needed it.
