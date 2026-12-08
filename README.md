# BWC Domain Finder

A company website research and review tool with a free local Python research mode and a static browser review interface.

## Free-source discovery upgrade (November 2026)
- Wikidata entity searches in English and German, including simplified legal-name variants.
- English and German Wikipedia article searches, resolved to Wikidata entity IDs.
- Official-website P856 claims, name/alias similarity and ambiguous-candidate penalties.
- Optional country column during import, preserved in Excel export.
- Retry unmatched rows without overwriting reviewed domains.

**Important:** Wikipedia and Wikidata are connected sources, not independent confirmation. This upgrade improves candidate discovery, but cannot reliably cover all smaller manufacturers. The app does not scrape search engines, invent guessed domains, or claim verified ownership. Wikimedia APIs may throttle heavy batches; use modest batch sizes.

## Automated scraping / research mode (Windows, free)

GitHub Pages hosts the static review tool only. Browser JavaScript cannot reliably fetch search-result pages due to CORS and search-engine restrictions. The new **local Python app** supports automated DuckDuckGo searches with website-title and homepage evidence.

1. Install [Python 3.11 or 3.12](https://www.python.org/downloads/) on Windows and enable **Add python.exe to PATH** during setup.
2. Click **Code → Download ZIP** on this GitHub repository, and extract the ZIP.
3. Double-click **run_windows.bat** inside the extracted folder. This creates a virtual environment, installs dependencies and opens a Streamlit app (usually http://localhost:8501).
4. Upload a CSV/XLSX with a company name column, select columns, and click **Import company list**.
5. Set batch size **5 or 10** for the first test, then click **Start research**. The app saves results to `local_data/domain_finder.sqlite3` after each company.
6. Inspect evidence URLs, edit or approve results, and download an Excel/CSV export.

**Important:** Avoid launching multiple instances from the same folder simultaneously. If you restart the app, upload the same CSV again; previous research results are retained in the SQLite database and eligible rows are skipped by default. Keep a backup of the `local_data` folder between app upgrades.

### Search accuracy / limitations
- DuckDuckGo queries use the unofficial `ddgs` package, not a paid search API. Searches can fail due to throttling or changes to the search provider.
- Domain candidates are not automatically confirmed as official. Even high confidence is a heuristic based on page title, description and name matching; **manual review is required**.
- The application does not bypass CAPTCHAs, authentication, or rate limits.
- Public website retrieval is bounded (timeout + small landing-page read), and searches are paced. Observe website access restrictions.
- The entire list isn't processed in a background job: research runs when the local app is open and the batch is started.
- CSV/XLSX and results stay on your PC; formula-like text is escaped in saved-result and candidate-evidence exports. The local_data folder is gitignored.

### Automatic multi-engine domain finding
The local Streamlit app now tries DuckDuckGo, Bing and Google backends through the unofficial `ddgs` library, with a public Bing RSS fallback when possible. Results are checked against company homepage text. In the local interface choose **Find domains automatically** and a batch size up to 1500 to attempt the full imported list. Keep the local app process running. Results are saved after each company. Providers may rate-limit queries; don't assume every company will resolve. Existing data from the GitHub Pages site is separate and is not automatically imported into local SQLite.

### Country-aware saved results (local app)

The local database now identifies a company by its exact name and country (surrounding whitespace is ignored). Import a country column when researching companies with similar or identical names. Use consistent country spellings across imports.

On first launch after upgrading, the existing database is migrated automatically in one SQLite transaction. Previous domains, evidence, confidence, review status and notes are retained; previous records have a blank country because the older database did not save it. Blank-country records remain separate from country-specific records. No country is inferred. Back up the local_data directory before upgrading, and avoid running older versions against the upgraded database.

Country is included in the review table and CSV/XLSX exports. Automated retries cannot overwrite approved or rejected records.

### Local Wikidata discovery

The local Python scraper also queries Wikidata's public entity API for official website (P856) claims with closely matching names. These are additional candidates, not proof of ownership: the app still evaluates homepage evidence and flags competing domains. Entity links are recorded in notes. The structured lookup uses English labels and aliases, does not independently verify country, and may miss small companies or fail under provider throttling. Keep batch sizes modest and manually review results.

### Homepage redirect validation

The local scraper now follows at most four redirects before reading the final response and only accepts redirects that retain the original hostname (a leading www. is ignored). Cross-host redirects, non-HTTP(S) URLs, IP literals and invalid hostnames are rejected. This deliberately leaves some legitimate company rebrands or alternate-domain redirects for manual review. Homepage downloads are streamed and limited to 300,000 bytes of HTML; successful evidence records the final URL. These checks are not a guarantee that a hostname resolves to a public IP address or that the website belongs to the company.

### Search-provider cooldowns

The local app temporarily skips providers reporting throttling (including HTTP 429/403 or explicit CAPTCHA/rate-limit errors) for at least five minutes, and applies a one-minute cooldown for timeouts or HTTP 503. A longer HTTP Retry-After instruction takes precedence. Bing and Bing RSS share a cooldown; the app does not use RSS to circumvent a Bing limit.

When all providers are cooling down, the batch stops, saves completed results and leaves unfinished companies eligible for a later run. The interface shows the cooldown and the earliest available retry time. Restarting the local Python process clears these in-memory cooldowns; do not restart to circumvent provider restrictions. This is not a guarantee that every upstream provider exposes its throttling signal through ddgs.

### Persistent research cache

The local app stores successful, nonempty search candidate sets and successful homepage evidence in SQLite for 24 hours. Candidate sets are keyed by exact company name, country and result limit; homepage evidence is keyed by exact URL. Failed or empty discoveries and failed website requests are not cached. Cached evidence is labeled in result notes, and all candidates still require manual review.

Use **Force fresh research (ignore cache)** for a new lookup, or **Clear research cache** to remove cached data without deleting saved results. Retrying unmatched companies always bypasses the cache. Expired cache entries are removed when the database is opened. The cache is local to your PC; it does not change provider cooldown behavior.

### Saved research queue

Imported company/country pairs now persist in SQLite in import order, so reopening the local app restores the worklist without re-uploading a file. Append is the default; select Replace saved queue to start a different worklist. Invalid or empty imports leave the current queue unchanged. The queue progress display distinguishes pending, suggested, unmatched, approved and rejected records. Clear saved queue requires confirmation and removes only the worklist, not the saved domain research or cache. Existing saved results remain intact; lists imported before this upgrade need to be imported once more because the previous version stored them only in the browser session.

The app still runs one batch at a time. Reopen it and click Find domains automatically to continue after an interruption; this is not a background scheduler.

### Saved candidate comparison (local app)

The latest nonempty evaluated shortlist for each company/country pair is stored separately from the expiring research cache. Open **Compare researched domain candidates** to inspect ranks, pre-ambiguity confidence, name fit, source paths, homepage text, access errors and entity references. Shortlists survive restarting and clearing the cache. An empty retry does not erase previous evidence, and automated writes cannot replace approved or rejected records or their shortlists. Older results do not have historical shortlist data; only subsequent research produces it.

The comparison is read-only. Candidate confidence is a heuristic ranking aid, not verification, and country evidence remains unknown. Evaluation timestamps are not original source-fetch timestamps when cached evidence is used. A later nonempty retry replaces the shortlist; historical versions are not retained. Download candidate evidence as CSV or Excel to review or share the ranked alternatives with their source and homepage evidence. Text cells that could be interpreted as spreadsheet formulas are escaped; exports use the saved shortlist and make no additional network requests. The existing saved-results export remains unchanged.
