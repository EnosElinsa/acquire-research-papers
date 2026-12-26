# Roadmap

These are improvement priorities, not claims about current support.

## Near term

1. **Evaluate search trends.** Three synthetic topics now cover [ranking limits, retries and independent labels](research.md#evaluate-searches). Repeat the comparisons on independently judged topics and document how the labels were sampled.
2. **Improve IEEE institution diagnostics.** Test the [single-paper check](ieee.md#check-one-paper) across more institutions and simplify first-time setup.
3. **Productize ACM authorized access.** Design a dedicated visible, isolated, exact-host browser contract with the same fail-closed standards as IEEE; retain manual fallback when access or page shape is unknown.
4. **Extend incremental acquisition.** Combine the [rollback preview](library-and-authors.md#preview-plan) with a check of how restored files affect past deliveries.
5. **Expand composition guidance.** Build on the shipped recipes, input templates, and run summaries; evaluate optional init helpers after their contracts stabilize.

## Medium term

6. **Measure discovery quality.** Collect independent judgments across disciplines and document how labels were sampled. Compare [provider results](research.md#provider-results) using matched search budgets.
7. **Expand official enumeration.** Add exact, auditable venue adapters where an official index or API exists, especially for IEEE and ACM collections, without weakening identifier requirements.
8. **Improve batch scheduling.** Use [recorded retry times](acquisition.md#job-retries) to estimate remaining work across related deliveries.
9. **Expand checked portability.** Validate host integrations and IEEE browser workflows per operating system while retaining explicit file-credential setup and Windows DPAPI migration compatibility.
10. **Open a publisher plug-in contract.** Let users register exact approved hosts and tested page contracts for the generic adapter without accepting arbitrary redirects or generated citations.

ScienceDirect browser automation is deliberately not on the roadmap unless publisher policy and a safe official integration make it appropriate.
