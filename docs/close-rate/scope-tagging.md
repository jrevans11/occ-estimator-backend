# Scope Type / Scope Tags (close rate by scope)

Started Dec 1 2026 from Tyler's Nov 30 2026 sales-meeting ask: close rate by type of work.

## The two JobTread job fields
- **Scope Type** `22Pj7bvPPp32` - one pick, 20 options. The main bucket for close-rate reports.
- **Scope Tags** `22Pj7bwAqrKk` - multi-select, 18 trade buckets (every trade the job touches).
- Closing / pre-listing repairs are their own Scope Type ("Closing / Pre-listing Repairs"), with the trades as tags.
- The option lists live in `scope_tagging.py` here and `lib/scope-types.ts` in sales-lead-tool. Keep both identical to JobTread.

## Who fills them in on new leads
| Source | Scope Type | Scope Tags |
| --- | --- | --- |
| Sales Lead Tool form | picked by the person; closing/pre-listing locked to the closing bucket | - |
| Sales Lead Tool, Scope Type left blank | `/auto-scope-tag` (Claude reads the notes, keyword fallback) | same call |
| Wufoo forms (Home Repair, GVL, Remodel, Pre-listing, Closing) | `create_job()` -> `scope_tagging.auto_tag_job()` | same call |
| Closing-repair AI estimate (both entry points + rerun) | closing bucket if blank | trades from the estimate's cost groups, added |

Rules: never overwrite a Scope Type a person set; tags are only added; nothing here ever raises into intake or the estimator. Model: `SCOPE_TAG_MODEL` env var, default `CLAUDE_MODEL`.

## Backfill of past jobs
All 846 jobs were classified in the Claude Sheet "OCC Scope Backfill Review" (Review tab: Final Scope col F, Final Outcome col I, Suggested Tags col J, Tags Correction col K; Close Rates tab summarizes). After Jason's review: Scope Type = col F (skip "(unclassified)"), Scope Tags = col K if filled, else col J (split on "; "). Written once through the JobTread connector, one `updateJob` per job.

Open question as of Dec 1 2026: the exact write shape for the multi-select Scope Tags (a JSON list is assumed; values read back as one node per tag). `scope_tagging.write()` falls back to writing Scope Type alone if the tag write is refused, and logs it.
