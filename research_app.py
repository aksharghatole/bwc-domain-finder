"""BWC Domain Finder: local, resumable company-domain discovery."""
import io
import sqlite3
import pandas as pd
import streamlit as st
from scraper import connect, lookup, eligible_companies, write_result, company_key, all_providers_wait, provider_wait, PROVIDERS, clear_research_cache, load_queue, save_queue, clear_queue, queue_progress, load_candidate_snapshot, candidate_export_rows, safe_spreadsheet_records, select_candidate_for_review, add_manual_candidate

st.set_page_config(page_title="BWC Domain Finder — Research", page_icon="🔎", layout="wide")
st.title("BWC Domain Finder — Automated Research")
st.caption("Free multi-engine discovery (DuckDuckGo, Bing, Google via unofficial ddgs; Bing RSS fallback) + homepage evidence. Results are suggestions, not verified ownership. Runs locally; no paid API key.")
cx = connect()

uploaded = st.file_uploader("Upload CSV or XLSX with company names", type=["csv", "xlsx"])
if uploaded is not None:
    try:
        table = pd.read_excel(uploaded) if uploaded.name.lower().endswith(".xlsx") else pd.read_csv(uploaded, encoding="utf-8-sig")
        if table.empty:
            st.warning("The uploaded file has no rows.")
        else:
            cols = list(table.columns)
            company_col = st.selectbox("Company name column", cols, index=next((i for i, c in enumerate(cols) if "company" in str(c).lower()), 0))
            country_col = st.selectbox("Country column (optional)", ["None"] + cols, index=0)
            mode = st.radio("Import mode", ["Append to saved queue", "Replace saved queue"], horizontal=True)
            if st.button("Import company list", type="primary"):
                records = []
                for _, row in table.iterrows():
                    name = str(row.get(company_col, "")).strip()
                    if name and name.lower() != "nan":
                        country = str(row.get(country_col, "")).strip() if country_col != "None" else ""
                        records.append((name, country if country.lower() != "nan" else ""))
                skipped_blank = len(table) - len(records)
                pairs = [company_key(name, country) for name, country in records]
                unique_pairs = list(dict.fromkeys(pairs))
                duplicates = len(pairs) - len(unique_pairs)
                if unique_pairs:
                    total = save_queue(cx, unique_pairs, replace=mode == "Replace saved queue")
                    st.success(f"Imported {len(unique_pairs)} unique company/country pairs. Saved queue: {total}.")
                else:
                    st.warning("No valid companies found. The existing queue was not changed.")
                if duplicates:
                    st.caption(f"Skipped {duplicates} duplicate rows; country-specific records remain separate.")
                if skipped_blank:
                    st.caption(f"Skipped {skipped_blank} rows without a company name.")
    except Exception as e:
        st.error(f"Cannot read file: {e}")

# The ordered worklist and research results both survive application restarts.
companies = load_queue(cx)
with st.expander("Manage saved research queue"):
    st.caption("The queue is stored on this PC. Reopen the app to resume without re-uploading your file.")
    if companies:
        confirm_clear = st.checkbox("Confirm clearing the queue (keeps all research results)")
        if st.button("Clear saved queue", disabled=not confirm_clear):
            clear_queue(cx)
            st.rerun()
rows = pd.read_sql_query("SELECT * FROM results ORDER BY company, country", cx)
m1, m2, m3 = st.columns(3)
m1.metric("Companies in saved queue", len(companies))
m2.metric("Results saved", len(rows))
m3.metric("Domains suggested", int((rows["domain"].fillna("") != "").sum()) if not rows.empty else 0)

if companies:
    counts = queue_progress(companies, rows.fillna("").to_dict("records"))
    completed_count = len(companies) - counts["pending"]
    st.progress(completed_count / len(companies), text=f"Queue researched: {completed_count}/{len(companies)}")
    st.caption(f"Pending: {counts['pending']} | Suggested: {counts['suggested']} | "
               f"Unmatched: {counts['unmatched']} | Approved: {counts['approved']} | Rejected: {counts['rejected']}")

with st.expander("Search settings", expanded=True):
    batch = st.select_slider("Companies per run", options=[5, 10, 25, 50, 100, 250, 500, 1500], value=10)
    pause = st.slider("Delay between search requests (seconds)", 1.5, 8.0, 3.0, 0.5)
    retry_unmatched = st.checkbox("Retry researched companies without a domain", value=False)
    refresh_cache = st.checkbox("Force fresh research (ignore cache)", value=False)
    st.caption("Successful discovery and homepage evidence are cached locally for up to 24 hours. Retrying unmatched companies always uses fresh research.")
    if st.button("Clear research cache"):
        clear_research_cache(cx)
        st.success("Research cache cleared. Saved company results were not changed.")
    st.info("For a large foreground batch, select 1500 and keep this local app running. Research starts only when you click Find domains automatically and stays in the active Streamlit session; it is not a background job. Search providers may rate-limit or block automated queries; a successful lookup is not guaranteed. Progress is saved after every company. Start with 5–10 to confirm searching works.")

cooling = [(provider, provider_wait(provider)) for provider in PROVIDERS]
cooling = [(provider, seconds) for provider, seconds in cooling if seconds]
if cooling:
    st.warning("Search cooldowns: " + ", ".join(f"{provider}: {seconds}s" for provider, seconds in cooling)
               + ". Providers are skipped until their cooldown expires. Rerun the app to refresh this display.")

if st.button("Find domains automatically", type="primary", disabled=not bool(companies)):
    pending = eligible_companies(companies, rows.fillna("").to_dict("records"), retry_unmatched)[:batch]
    if not pending:
        st.success("No eligible companies remain in this batch. Enable retry unmatched to research missing domains again.")
    else:
        progress = st.progress(0)
        status = st.empty()
        completed = 0
        paused = False
        for i, (company, country) in enumerate(pending, 1):
            if all_providers_wait():
                paused = True
                break
            status.write(f"Researching {i}/{len(pending)}: **{company}** ({country or 'country unspecified'})")
            try:
                result = lookup(company, country, pause=pause, cx=cx, refresh=refresh_cache or retry_unmatched)
            except Exception as e:
                result = {"status": "review", "notes": f"Research error: {type(e).__name__}: {str(e)[:150]}"}
            if not result.get("domain") and all_providers_wait():
                # A provider outage is not evidence that a company lacks a domain.
                paused = True
                break
            write_result(cx, company, result, country=country)
            completed += 1
            progress.progress(completed / len(pending))
        if paused:
            status.warning(f"Paused after saving {completed} of {len(pending)} companies. "
                           f"All search providers are cooling down. Retry in {all_providers_wait()} seconds; "
                           "unfinished companies remain eligible.")
        else:
            st.success(f"Finished {completed} companies. Saved to local_data/domain_finder.sqlite3")
            st.rerun()

st.subheader("Saved research")
rows = pd.read_sql_query("SELECT * FROM results ORDER BY company, country", cx)
if not rows.empty:
    if (rows["country"] == "").any():
        st.caption("Blank country means unspecified, including records migrated from the older database. These remain separate from country-specific results.")
    view = rows.copy()
    view["status"] = view["status"].fillna("review")
    edited = st.data_editor(
        view, hide_index=True, use_container_width=True, num_rows="fixed",
        disabled=["company", "country", "evidence_url", "evidence_title", "matched_name", "checked_at"],
        column_config={
            "evidence_url": st.column_config.LinkColumn("Evidence URL"),
            "confidence": st.column_config.NumberColumn("Confidence", min_value=0, max_value=100),
            "status": st.column_config.SelectboxColumn("Status", options=["review", "approved", "rejected"]),
        }, key="review_grid"
    )
    if st.button("Save reviewed domain/status changes"):
        for _, row in edited.iterrows():
            cx.execute("UPDATE results SET domain=?, confidence=?, status=?, notes=? WHERE company=? AND country=?",
                       (str(row["domain"] or ""), int(row["confidence"] or 0),
                        str(row["status"] or "review"), str(row["notes"] or ""), str(row["company"]), str(row["country"])))
        cx.commit()
        st.rerun()
    # Imported names, notes and evidence are untrusted spreadsheet text. Escape
    # formula-like cells in downloads without changing the saved research or UI.
    export_rows = safe_spreadsheet_records(rows.to_dict(orient="records"))
    export_frame = pd.DataFrame(export_rows, columns=rows.columns)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_frame.to_excel(writer, index=False, sheet_name="Domains")
    st.download_button("Download Excel", output.getvalue(), file_name="bwc_company_domains.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    st.download_button("Download CSV", export_frame.to_csv(index=False).encode("utf-8-sig"),
                       file_name="bwc_company_domains.csv", mime="text/csv")
else:
    st.info("Import a CSV/XLSX or resume your saved queue to see domain candidates here.")

with st.expander("Compare researched domain candidates"):
    # Include researched records without a shortlist so reviewers can add an external candidate.
    snapshot_keys = cx.execute("""SELECT company, country FROM results
        UNION SELECT company, country FROM candidate_snapshots
        ORDER BY company, country""").fetchall()
    if not snapshot_keys:
        st.info("Run research to save candidate evidence. Older results have no saved shortlist yet.")
    else:
        key = st.selectbox("Company to compare", snapshot_keys,
                           format_func=lambda pair: f"{pair[0]} — {pair[1] or 'country unspecified'}")
        candidates, evaluated_at = load_candidate_snapshot(cx, *key)
        current = cx.execute("SELECT domain, status FROM results WHERE company=? AND country=?", key).fetchone()
        if current:
            st.write(f"Currently saved: {current[0] or 'no domain'} ({current[1]})")
        st.caption(f"Last nonempty shortlist evaluated: {evaluated_at}. Cached source evidence may be older. "
                   "Rank and confidence are heuristics before the competing-domain penalty, not proof of ownership. "
                   "Country identity is not yet independently verified.")
        if candidates:
            comparison = pd.DataFrame([{
                "Rank": item["rank"], "Domain": item["domain"],
                "Confidence": item["confidence"], "Name fit": item["name_score"],
                "Country evidence": item["country_evidence"],
                "Sources": ", ".join(item["discovery_sources"]),
                "Evidence URL": item["evidence_url"],
                "Access error": item["access_error"],
            } for item in candidates])
            st.dataframe(comparison, hide_index=True, use_container_width=True,
                         column_config={"Evidence URL": st.column_config.LinkColumn("Evidence URL")})
            current_domain, current_status = current or ("", "")
            export_rows = candidate_export_rows(key[0], key[1], candidates, evaluated_at,
                                               current_domain or "", current_status or "")
            export_frame = pd.DataFrame(export_rows)
            csv_data = export_frame.to_csv(index=False).encode("utf-8-sig")
            st.download_button("Download candidate evidence CSV", csv_data,
                               file_name="bwc_candidate_evidence.csv", mime="text/csv")
            workbook = io.BytesIO()
            with pd.ExcelWriter(workbook, engine="openpyxl") as writer:
                export_frame.to_excel(writer, index=False, sheet_name="Candidate evidence")
            st.download_button("Download candidate evidence Excel", workbook.getvalue(),
                               file_name="bwc_candidate_evidence.xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            domain = st.selectbox("Inspect evidence", [item["domain"] for item in candidates])
            detail = next(item for item in candidates if item["domain"] == domain)
            st.text(detail["homepage_evidence"] or "No accessible homepage evidence.")
            st.text(detail["notes"])
            if detail["source_entities"]:
                st.text("Structured source entities: " + ", ".join(detail["source_entities"]))
            can_select = not current or (current[1] or "").casefold() not in {"approved", "rejected"}
            if not can_select:
                st.info("This result is approved or rejected. Its saved domain is protected from candidate replacement.")
            else:
                confirm_selection = st.checkbox(
                    "I reviewed this candidate evidence and want to save the domain for manual review.",
                    key="confirm_candidate_review_selection",
                )
                if st.button("Select this domain for review", disabled=not confirm_selection):
                    try:
                        select_candidate_for_review(cx, key[0], key[1], domain)
                    except ValueError as exc:
                        st.error(str(exc))
                    else:
                        st.success("Candidate saved as the current domain suggestion with review status. It is not verified or approved.")
                        st.rerun()
            st.caption("Selecting a candidate records it for manual review only. Approved or rejected records are never replaced.")
        with st.form("manual_candidate_evidence"):
            st.subheader("Add a manually found domain")
            st.caption("Provide a public source URL. This records provenance only; it does not verify ownership or country.")
            manual_domain = st.text_input("Domain")
            manual_source = st.text_input("Evidence source URL")
            manual_note = st.text_input("Reviewer note (optional)")
            save_manual = st.form_submit_button("Add candidate evidence")
        if save_manual:
            try:
                add_manual_candidate(cx, key[0], key[1], manual_domain, manual_source, manual_note)
            except ValueError as exc:
                st.error(str(exc))
            else:
                st.success("Candidate evidence saved without approval or an ownership claim.")
                st.rerun()


st.caption("Avoid bulk scraping websites where access is prohibited. DuckDuckGo search is accessed via an unofficial library; availability and permitted use may change. The app does not bypass CAPTCHAs or rate limits.")
