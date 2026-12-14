const $ = (id) => document.getElementById(id);
const locationPicker = new LocationPicker();
let activeQuery = null;
let jobs = [];
let page = 1;
let pages = 1;
let latestRequest = 0;
let statusTimer = null;

async function getJSON(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

async function loadCandidates() {
  try {
    const data = await getJSON("/api/resume-profiles");
    const select = $("candidate");
    select.replaceChildren(new Option("Select a candidate", ""));
    for (const profile of data.profiles) select.add(new Option(profile.name, profile.id));
    if (!data.profiles.length) $("match-status").textContent = "Create a candidate in Profile Creation first.";
  } catch (error) {
    $("candidate").replaceChildren(new Option("Unable to load candidates", ""));
    $("match-status").textContent = `Unable to load candidates: ${error.message}`;
  }
}

async function refreshIndexStatus() {
  clearTimeout(statusTimer);
  try {
    const data = await getJSON("/api/resume-index-status");
    $("index-status").textContent = `Title index: ${data.status}. ${data.message}`;
    $("build-index").disabled = data.status === "building";
    if (data.status === "building") statusTimer = setTimeout(refreshIndexStatus, 3000);
  } catch (error) {
    $("index-status").textContent = `Unable to check title index: ${error.message}`;
  }
}

$("build-index").addEventListener("click", async () => {
  $("build-index").disabled = true;
  try {
    const data = await getJSON("/api/resume-index-build", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    $("index-status").textContent = data.message;
    await refreshIndexStatus();
  } catch (error) {
    $("index-status").textContent = `Unable to build title index: ${error.message}`;
    $("build-index").disabled = false;
  }
});

function locationText(location) {
  const place = [location.city_name, location.state_abbv, location.country && countryName(location.country)]
    .filter(Boolean).join(", ");
  const workType = [location.is_remote ? "Remote" : "", location.is_hybrid ? "Hybrid" : ""].filter(Boolean).join(" / ");
  return [place, workType].filter(Boolean).join(" · ") || "Location unspecified";
}

function scoreText(job) {
  return job.score === null ? "No job title to compare" : `Weighted score ${job.score.toFixed(3)}`;
}

function qualificationText(job) {
  if (!job.degrees_held.length) return "Degrees: none entered in the candidate's profile";
  const matched = job.degrees_matched.length ? job.degrees_matched.join(", ") : "none";
  const implied = !job.degrees_matched.length && job.degrees_implied_matched.length
    ? ` · Half credit: mentions a lower degree you also hold (${job.degrees_implied_matched.join(", ")})` : "";
  return `Degrees mentioned: ${job.degrees_matched.length} of ${job.degrees_held.length} listed (${matched})${implied} · Qualification score: ${job.qualification_score.toFixed(3)}`;
}

function duplicateSection(job) {
  const details = document.createElement("details");
  details.className = "duplicate-postings";
  details.append(textElement("summary", `${job.duplicate_count} postings with this title at ${job.company || "this company"}`));
  for (const posting of job.postings) {
    const row = document.createElement("p");
    row.className = "job-facts";
    row.append(`Job ID ${posting.id} · ${posting.locations.map(locationText).join(" | ") || "Location unspecified"} · `);
    try {
      const url = new URL(posting.job_url);
      if (url.protocol === "https:" || url.protocol === "http:") {
        const link = textElement("a", "Apply", "apply-link");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        row.append(link);
      }
    } catch {
      row.append("no valid link");
    }
    details.append(row);
  }
  return details;
}

function textElement(tag, text, className) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.textContent = text;
  return element;
}

function show(job) {
  const detail = $("job-detail");
  detail.replaceChildren(
    textElement("p", job.company || "Unknown company", "detail-kicker"),
    textElement("h1", job.title || "Untitled job"),
    textElement("p", scoreText(job), "job-facts"),
    textElement("p", job.score === null ? "" : job.score_basis === "posting"
      ? "Matched against this posting's own description."
      : "Matched against the typical description for this title; this posting has not been read yet.", "job-facts"),
    textElement("p", `Job ID: ${job.id} · ATS: ${job.ats_vendor || "Unknown"} · Employment type: ${job.employment_type || "n/a"}`, "job-facts"),
    textElement("p", `Published: ${job.published_date || "Unknown"} · Last scanned: ${job.last_scanned || "Unknown"}`, "job-facts"),
  );
  if (job.duplicate_count > 1) detail.append(duplicateSection(job));
  if (job.score !== null) {
    detail.append(textElement(
      "p",
      `Title cosine: ${job.title_score.toFixed(3)} · Closest title: ${job.matched_title || "none entered"}`,
      "job-facts",
    ));
    detail.append(textElement("p", qualificationText(job), "job-facts"));
    if (job.cluster_score !== null) {
      detail.append(textElement(
        "p",
        `Work experience matrix similarity: ${job.cluster_score.toFixed(3)} · Closest experience: ${job.cluster_matched_title} · Closest distance: ${job.cluster_distance.toFixed(2)}${job.position_estimated ? " · Estimated job position" : ""}`,
        "job-facts",
      ));
    }
    if (job.activity_score !== null) {
      detail.append(textElement(
        "p",
        `Activity similarity: ${job.activity_score.toFixed(3)} · Closest activity: ${job.activity_matched_name}`,
        "job-facts",
      ));
    }
  }
  if (job.locations.length) {
    const section = document.createElement("section");
    section.className = "locations-section";
    section.append(textElement("h2", "Locations"));
    for (const location of job.locations) section.append(textElement("span", locationText(location), "location-chip"));
    detail.append(section);
  }
  if (job.job_url) {
    try {
      const url = new URL(job.job_url);
      if (url.protocol === "https:" || url.protocol === "http:") {
        const link = textElement("a", "Apply", "apply-link");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        detail.append(link);
      }
    } catch {
      detail.append(textElement("p", "This posting has an invalid application URL.", "error"));
    }
  }
  const section = document.createElement("section");
  section.className = "description-section";
  section.append(textElement("h2", "Description"), textElement("div", job.description || "No description available.", "description"));
  detail.append(section);
}

function pendingText(data) {
  if (data.stage === "ranking") return data.message;
  const block = `block ${data.window.toLocaleString()} of ${data.windows.toLocaleString()}`;
  if (!data.total) return `Preparing ${block} (results from rank ${data.first_rank.toLocaleString()})…`;
  return `Scoring ${block} (results from rank ${data.first_rank.toLocaleString()}) against each posting's full description: ${data.done.toLocaleString()} of ${data.total.toLocaleString()} read. This only happens once per block.`;
}

async function loadMatches() {
  if (!activeQuery) return;
  const requestId = ++latestRequest;
  $("match-status").classList.remove("failed");
  const params = new URLSearchParams({ profile: activeQuery.profile, page });
  if (activeQuery.duplicates) params.set("duplicates", "1");
  if (activeQuery.location.length) params.set("location", JSON.stringify(activeQuery.location));
  $("match-status").textContent = "Searching all eligible postings… The first search may take longer while matrix positions are prepared.";
  $("job-list").replaceChildren();
  $("job-detail").replaceChildren(textElement("p", "Select a matching job to review its details.", "empty-state"));
  try {
    let data;
    for (;;) {
      data = await getJSON(`/api/resume-matches?${params}`);
      if (requestId !== latestRequest) return;
      if (!data.pending) break;
      $("match-status").textContent = pendingText(data);
      await new Promise((resolve) => setTimeout(resolve, 1000));
      if (requestId !== latestRequest) return;
    }
    jobs = data.jobs;
    page = data.page;
    pages = data.pages;
    $("result-count").textContent = data.total === data.total_postings
      ? `${data.total.toLocaleString()} postings`
      : `${data.total.toLocaleString()} jobs · ${data.total_postings.toLocaleString()} postings`;
    $("page-label").textContent = `Page ${page.toLocaleString()} of ${pages.toLocaleString()}`;
    $("first-page").disabled = $("previous-page").disabled = page <= 1;
    $("next-page").disabled = $("last-page").disabled = page >= pages;
    for (const [index, job] of jobs.entries()) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "job-row";
      button.dataset.index = index;
      button.append(
        textElement("span", job.title || "Untitled job", "job-row-title"),
        textElement("span", `${job.company || "Unknown company"}${job.duplicate_count > 1 ? ` · ${job.duplicate_count} postings` : ""}`, "job-row-company"),
        textElement("span", `${scoreText(job)}${job.matched_title ? ` · Title: ${job.title_score.toFixed(3)}${job.cluster_score === null ? "" : ` · Work: ${job.cluster_score.toFixed(3)}`}${job.activity_score === null ? "" : ` · Activities: ${job.activity_score.toFixed(3)}`} · Degrees: ${job.qualification_score.toFixed(3)}` : ""}`, "job-row-meta"),
      );
      if (job.locations.length) button.append(textElement("span", job.locations.map(locationText).join(" | "), "job-row-meta"));
      $("job-list").append(button);
    }
    if (!jobs.length) $("job-list").append(textElement("p", "No postings match this location.", "empty-state"));
    const notes = [];
    if (data.unparsed_degrees) {
      notes.push(`${data.unparsed_degrees.toLocaleString()} postings have no parsed degrees yet and score 0 for degrees. Run: python -m Resume_Matcher.degree_parser`);
    }
    if (data.windows && data.windows.scoring_next) notes.push("Scoring the next block of results in the background.");
    $("match-status").textContent = notes.join(" ");
  } catch (error) {
    if (requestId !== latestRequest) return;
    jobs = [];
    $("result-count").textContent = "Search failed";
    $("first-page").disabled = $("previous-page").disabled = $("next-page").disabled = $("last-page").disabled = true;
    $("match-status").textContent = `Unable to find matches: ${error.message}`;
    $("match-status").classList.add("failed");
  }
}

$("search-button").addEventListener("click", () => {
  const profile = $("candidate").value;
  if (!profile) {
    $("match-status").textContent = "Select a candidate first.";
    return;
  }
  activeQuery = { profile, location: locationPicker.value(), duplicates: $("show-duplicates").checked };
  page = 1;
  loadMatches();
});
$("candidate").addEventListener("change", () => {
  ++latestRequest;
  activeQuery = null;
  jobs = [];
  $("job-list").replaceChildren();
  $("job-detail").replaceChildren(textElement("p", "Select a matching job to review its details.", "empty-state"));
  $("result-count").textContent = "Select Find matches to search.";
  $("first-page").disabled = $("previous-page").disabled = $("next-page").disabled = $("last-page").disabled = true;
});
$("job-list").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-index]");
  if (!button) return;
  document.querySelectorAll("#job-list .job-row").forEach((row) => row.classList.remove("active"));
  button.classList.add("active");
  show(jobs[Number(button.dataset.index)]);
});
$("first-page").addEventListener("click", () => { page = 1; loadMatches(); });
$("previous-page").addEventListener("click", () => { if (page > 1) { page--; loadMatches(); } });
$("next-page").addEventListener("click", () => { if (page < pages) { page++; loadMatches(); } });
$("last-page").addEventListener("click", () => { page = pages; loadMatches(); });
function exportQuery() {
  const profile = $("candidate").value;
  if (!profile) return null;
  return activeQuery || { profile, location: locationPicker.value(), duplicates: $("show-duplicates").checked };
}

let exporting = false;
$("export-button").addEventListener("click", async () => {
  const query = exportQuery();
  const status = $("export-status");
  status.classList.remove("failed");
  if (!query) {
    status.textContent = "Select a candidate first.";
    return;
  }
  const count = Number($("export-count").value);
  if (!Number.isInteger(count) || count < 1 || count > 1000) {
    status.textContent = "Enter a whole number of jobs from 1 to 1,000.";
    status.classList.add("failed");
    return;
  }
  if (exporting) return;
  exporting = true;
  $("export-button").disabled = true;
  const body = JSON.stringify({
    profile: query.profile, count, duplicates: query.duplicates,
    location: query.location.length ? JSON.stringify(query.location) : "",
  });
  status.textContent = `Preparing the top ${count.toLocaleString()} jobs…`;
  try {
    let data;
    for (;;) {
      data = await getJSON("/api/resume-export", {
        method: "POST", headers: { "Content-Type": "application/json" }, body,
      });
      if (!data.pending) break;
      status.textContent = `Export waiting: ${pendingText(data)}`;
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
    status.textContent = `Exported ${data.added.toLocaleString()} new jobs to career_op (${data.skipped.toLocaleString()} of the top ${data.requested.toLocaleString()} were already there). Database now holds ${data.total_in_database.toLocaleString()} jobs.`;
  } catch (error) {
    status.textContent = `Unable to export jobs: ${error.message}`;
    status.classList.add("failed");
  } finally {
    exporting = false;
    $("export-button").disabled = false;
  }
});
loadCandidates();
locationPicker.load();
refreshIndexStatus();
