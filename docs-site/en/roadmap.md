# Roadmap

These are improvement priorities, not claims about current support.

## Near term

1. **Evaluate search trends.** Three synthetic topics now cover [ranking limits, retries and independent labels](research.md#evaluate-searches). Repeat the comparisons on independently judged topics and document how the labels were sampled.
2. **Improve IEEE institution diagnostics.** The development build [checks a specific paper](ieee.md#check-one-paper) and suggests next steps. Test the guidance across more institutions and simplify first-time setup.
3. **Productize ACM authorized access.** Design a dedicated visible, isolated, exact-host browser contract with the same fail-closed standards as IEEE; retain manual fallback when access or page shape is unknown.
4. **Extend incremental acquisition.** The development build can [preview library updates](library-and-authors.md#preview-library) and [flag plan actions that affect deliveries](library-and-authors.md#plan-impact). Next, show which changes a rollback would undo.
5. **Expand composition guidance.** Build on the shipped recipes, input templates, and run summaries; evaluate optional init helpers after their contracts stabilize.

## Medium term

6. **Measure discovery quality.** Collect independent judgments across disciplines and document how labels were sampled. Measure individual sources separately from the merged rankings already covered by the development CLI.
7. **Expand official enumeration.** Add exact, auditable venue adapters where an official index or API exists, especially for IEEE and ACM collections, without weakening identifier requirements.
8. **Improve batch scheduling.** The development build [remembers HTTP 429 deadlines](acquisition.md#retry-after) across reruns in the same directory. Next, make the remaining wait visible in job summaries.
9. **Expand checked portability.** Validate host integrations and IEEE browser workflows per operating system while retaining explicit file-credential setup and Windows DPAPI migration compatibility.
10. **Open a publisher plug-in contract.** Let users register exact approved hosts and tested page contracts for the generic adapter without accepting arbitrary redirects or generated citations.

ScienceDirect browser automation is deliberately not on the roadmap unless publisher policy and a safe official integration make it appropriate.
