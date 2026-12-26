# Roadmap

These are improvement priorities, not claims about current support.

## Near term

1. **Evaluate search trends.** The development build [scores rankings against independent labels](research.md#evaluate-searches). Expand the two synthetic cases to cover more ranking limits and repeat the comparisons with independently judged topics.
2. **Improve IEEE institution diagnostics.** Extend the current named-profile doctor with clearer first-use adaptation and live access diagnostics while keeping secrets private.
3. **Productize ACM authorized access.** Design a dedicated visible, isolated, exact-host browser contract with the same fail-closed standards as IEEE; retain manual fallback when access or page shape is unknown.
4. **Extend safe delta acquisition.** Build on the existing library import/update plans to bind new frozen selections while preserving verified files.
5. **Expand composition guidance.** Build on the shipped recipes, input templates, and run summaries; evaluate optional init helpers after their contracts stabilize.

## Medium term

6. **Measure discovery quality.** Collect independent judgments across disciplines and document how labels were sampled. Measure individual sources separately from the merged rankings already covered by the development CLI.
7. **Expand official enumeration.** Add exact, auditable venue adapters where an official index or API exists, especially for IEEE and ACM collections, without weakening identifier requirements.
8. **Improve batch scheduling.** Build on per-host parallelism, checkpoints, and pauses with retry scheduling across runs, while preserving rate limits and shared-session safety.
9. **Expand checked portability.** Validate host integrations and IEEE browser workflows per operating system while retaining explicit file-credential setup and Windows DPAPI migration compatibility.
10. **Open a publisher plug-in contract.** Let users register exact approved hosts and tested page contracts for the generic adapter without accepting arbitrary redirects or generated citations.

ScienceDirect browser automation is deliberately not on the roadmap unless publisher policy and a safe official integration make it appropriate.
