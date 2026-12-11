---
name: accessibility-audit
description: "Run live WCAG 2.2 AA accessibility audits against rendered web pages with axe-core and pa11y using a fail-closed script, and track manual keyboard, zoom, contrast, and screen-reader checks separately. Use when auditing a running URL or rendered DOM for WCAG 2.2 AA defects. Not for static UI code review (use skills/Third-Party/web-design-guidelines/SKILL.md), multi-dimension technical design audits (use skills/Third-Party/impeccable/reference/audit.md), or PR diff UX review (use skills/Third-Party/review-team/reviewers/product-ux-accessibility-reviewer.md)."
---

# Accessibility audit

Audit a running web page against WCAG 2.2 AA with automated browser scans and explicit manual checks.

This skill is not for static UI guideline reviews (`skills/Third-Party/web-design-guidelines/SKILL.md`), multi-dimension technical quality audits (`skills/Third-Party/impeccable/reference/audit.md`), or PR diff UX reviews (`skills/Third-Party/review-team/reviewers/product-ux-accessibility-reviewer.md`).

## Check prerequisites

Install these binaries on `PATH` before you start:

- `node`, version 18 or newer
- `axe`, from `@axe-core/cli`
- `pa11y`

Have a live `http://` or `https://` URL ready. For a local app, start the dev or preview server first.

## Run the automated scan

Run the fail-closed wrapper script from this skill directory:

```bash
bash scripts/audit-a11y.sh https://example.com
```

To save the raw engine reports with the merged summary, pass `--out-dir`:

```bash
bash scripts/audit-a11y.sh --out-dir ./a11y-report https://example.com
```

The script runs both engines:

- `axe` with tags `wcag2a,wcag2aa,wcag21a,wcag21aa,wcag22aa`
- `pa11y` with `--standard WCAG2AA --reporter json`

The script exits non-zero if `node`, `axe`, or `pa11y` is missing, or if either engine fails. It also exits non-zero if either report is missing, empty, or invalid JSON. Never ignore a non-zero exit code or report a partial scan as passing.

When both engines succeed, the script exits with code `0` and prints a JSON summary to stdout with these top-level fields:

- `engines.axe` and `engines.pa11y` status and counts
- `findings.axe` and `findings.pa11y` issue lists
- `summary.automatedChecksOnly` (`true`) and `summary.manualChecksPending`

## Complete manual WCAG 2.2 AA checks

Automated scanners catch programmatic HTML and ARIA errors. They miss focus order, focus visibility, reflow, contrast over images, and screen-reader phrasing.

Keep automated results separate from manual checks. When you have browser and assistive-technology access, test each area below and record its status as `Pass`, `Fail`, or `Not tested`:

- **Keyboard navigation.** Move through the page with `Tab` and `Shift+Tab`, and activate controls with `Enter` and `Space`. Close dialogs with `Escape`. Check that focus stays visible, follows a logical order, and never gets trapped.
- **Zoom and reflow.** View the page at 200% zoom and at 320 CSS px viewport width. Confirm that text stays readable without horizontal scrolling, overlapping text, or clipped controls.
- **Color contrast and non-color cues.** Check that normal text meets a 4.5:1 ratio and that large text and UI components meet a 3:1 ratio. Test default, hover, focus, disabled, and dark states, including text over images or gradients. Confirm that errors and status changes do not rely on color alone.
- **Screen-reader semantics.** Navigate by landmarks, headings, and form fields in VoiceOver, NVDA, or Orca. Confirm that accessible names, error announcements, and `aria-live` updates match the visual state.

Never report an untested manual check as verified. Never claim full WCAG 2.2 AA compliance from automated scans alone.

## Report findings and verify fixes

Write the audit report in this order:

1. **Automated findings.** Group `axe` and `pa11y` findings by rule ID or code, impact or type, WCAG criterion, and DOM selector. Include the target URL and total counts from the script output.
2. **Manual check status.** List all four manual categories with status (`Pass`, `Fail`, or `Not tested`). State how you verified each passing item and give reproduction steps for each failure.
3. **Remediation order.** Fix keyboard blockers and missing accessible names first, then fix contrast and landmark defects. Use native HTML elements instead of custom ARIA roles when native elements fit.

After you apply fixes, run `bash scripts/audit-a11y.sh <url>` again and repeat every failed manual check.
