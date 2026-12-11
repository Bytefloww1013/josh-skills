#!/usr/bin/env bash
set -euo pipefail

usage() {
	cat <<'EOF'
Usage: audit-a11y.sh [--out-dir <dir>] <url>

Run axe-core and pa11y against a live HTTP or HTTPS URL and print a JSON
summary to stdout. The script exits non-zero if a required binary is missing,
if either engine fails, or if either engine fails to write a report or writes
empty or invalid JSON.

Options:
  -o, --out-dir <dir>  Write axe.json, pa11y-report.json, and summary.json to <dir>.
  -h, --help           Show this help message.
EOF
}

out_dir=""
url=""
parsing_options=1

while [ "$#" -gt 0 ]; do
	if [ "$parsing_options" -eq 1 ]; then
		case "$1" in
			-h|--help)
				usage
				exit 0
				;;
			-o|--out-dir)
				if [ "$#" -lt 2 ] || [ -z "$2" ]; then
					printf '%s\n' "error: --out-dir requires a directory path" >&2
					exit 2
				fi
				out_dir="$2"
				shift 2
				continue
				;;
			--out-dir=*)
				out_dir="${1#--out-dir=}"
				if [ -z "$out_dir" ]; then
					printf '%s\n' "error: --out-dir requires a directory path" >&2
					exit 2
				fi
				shift
				continue
				;;
			--)
				parsing_options=0
				shift
				continue
				;;
			-*)
				printf '%s\n' "error: unknown option" >&2
				exit 2
				;;
		esac
	fi

	if [ -n "$url" ]; then
		printf '%s\n' "error: expected a single target URL" >&2
		exit 2
	fi
	url="$1"
	shift
done

if [ -z "$url" ]; then
	printf '%s\n' "error: missing target URL" >&2
	exit 2
fi

if ! command -v node >/dev/null 2>&1; then
	printf '%s\n' "error: missing required binary: node" >&2
	exit 127
fi

if ! node -e '
const raw = process.argv[1];
if (!raw || /[\s\x00-\x1f\x7f]/.test(raw)) {
	process.exit(1);
}
if (!/^https?:\/\/[^/?#]+/.test(raw)) {
	process.exit(1);
}
let parsed;
try {
	parsed = new URL(raw);
} catch {
	process.exit(1);
}
if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
	process.exit(1);
}
if (!parsed.hostname) {
	process.exit(1);
}
' -- "$url"; then
	printf '%s\n' "error: target URL must be a valid http:// or https:// URL without whitespace" >&2
	exit 2
fi

missing_tools=0
for tool in axe pa11y; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		printf 'error: missing required binary: %s\n' "$tool" >&2
		missing_tools=1
	fi
done
if [ "$missing_tools" -ne 0 ]; then
	exit 127
fi

scratch_dir="$(mktemp -d 2>/dev/null)" || {
	printf '%s\n' "error: could not create a scratch directory" >&2
	exit 1
}
cleanup() {
	if [ -n "$scratch_dir" ] && [ -d "$scratch_dir" ]; then
		rm -rf -- "$scratch_dir" 2>/dev/null || true
	fi
}
trap cleanup EXIT

if [ -n "$out_dir" ]; then
	case "$out_dir" in
		-*) out_dir="./$out_dir" ;;
	esac
	if ! mkdir -p -- "$out_dir" 2>/dev/null; then
		printf '%s\n' "error: could not create --out-dir" >&2
		exit 1
	fi
	if ! rm -f -- "$out_dir/axe.json" "$out_dir/pa11y-report.json" "$out_dir/summary.json" 2>/dev/null; then
		printf '%s\n' "error: could not clear existing reports in --out-dir" >&2
		exit 1
	fi
fi

axe_tags="wcag2a,wcag2aa,wcag21a,wcag21aa,wcag22aa"
pa11y_standard="WCAG2AA"
axe_json="$scratch_dir/axe.json"
pa11y_json="$scratch_dir/pa11y-report.json"
axe_log="$scratch_dir/axe.log"
axe_err="$scratch_dir/axe.err"
pa11y_err="$scratch_dir/pa11y.err"

axe_status=0
{ axe "$url" --tags "$axe_tags" --dir "$scratch_dir" --save axe.json >"$axe_log"; } 2>"$axe_err" || axe_status=$?

pa11y_status=0
{ pa11y --standard "$pa11y_standard" --reporter json "$url" >"$pa11y_json"; } 2>"$pa11y_err" || pa11y_status=$?

engine_failed=0
if [ "$axe_status" -ne 0 ]; then
	printf 'error: axe failed with exit status %d\n' "$axe_status" >&2
	engine_failed=1
fi
if [ "$pa11y_status" -ne 0 ] && [ "$pa11y_status" -ne 2 ]; then
	printf 'error: pa11y failed with exit status %d\n' "$pa11y_status" >&2
	engine_failed=1
fi
if [ "$engine_failed" -ne 0 ]; then
	exit 1
fi

node -e '
const fs = require("node:fs");
const path = require("node:path");

const [axePath, pa11yPath, pa11yStatusRaw, targetUrl, outDir, axeTagsRaw, pa11yStandard] = process.argv.slice(1);
const pa11yStatus = Number.parseInt(pa11yStatusRaw, 10);

function fail(message) {
	process.stderr.write("error: " + message + "\n");
	process.exit(1);
}

function stripCredentials(rawUrl) {
	try {
		const parsed = new URL(rawUrl);
		if (!parsed.username && !parsed.password) {
			return rawUrl;
		}
		parsed.username = "";
		parsed.password = "";
		return parsed.toString();
	} catch {
		return "";
	}
}

function readJsonReport(filePath, engineName) {
	if (!filePath || !fs.existsSync(filePath)) {
		fail(engineName + " did not write an output report");
	}
	let raw;
	try {
		raw = fs.readFileSync(filePath, "utf8");
	} catch {
		fail("could not read " + engineName + " output report");
	}
	if (!raw.trim()) {
		fail(engineName + " wrote empty output");
	}
	try {
		return JSON.parse(raw);
	} catch {
		fail(engineName + " wrote malformed JSON");
	}
}

function isPlainObject(value) {
	return value !== null && typeof value === "object" && !Array.isArray(value);
}

const axeRaw = readJsonReport(axePath, "axe");
let axeRuns;
if (Array.isArray(axeRaw)) {
	if (axeRaw.length === 0) {
		fail("axe report array is empty");
	}
	axeRuns = axeRaw;
} else if (isPlainObject(axeRaw)) {
	axeRuns = [axeRaw];
} else {
	fail("axe report has an invalid top-level JSON type");
}

const axeFindings = [];
const axeTestedUrls = [];
const axeIncompleteRules = [];
let axePassCount = 0;
let axeIncompleteCount = 0;

for (const run of axeRuns) {
	if (!isPlainObject(run) || !Array.isArray(run.violations)) {
		fail("axe report entry is missing a violations array");
	}
	if (typeof run.url === "string") {
		const rawTestedUrl = run.url.trim();
		if (!rawTestedUrl.startsWith("http://") && !rawTestedUrl.startsWith("https://")) {
			fail("axe did not load an http or https page");
		}
		const testedUrl = stripCredentials(rawTestedUrl);
		if (testedUrl && !axeTestedUrls.includes(testedUrl)) {
			axeTestedUrls.push(testedUrl);
		}
	}
	if (Array.isArray(run.passes)) {
		axePassCount += run.passes.length;
	}
	if (Array.isArray(run.incomplete)) {
		axeIncompleteCount += run.incomplete.length;
		for (const item of run.incomplete) {
			if (isPlainObject(item) && typeof item.id === "string" && item.id && !axeIncompleteRules.includes(item.id)) {
				axeIncompleteRules.push(item.id);
			}
		}
	}
	for (const violation of run.violations) {
		if (!isPlainObject(violation)) {
			fail("axe violations array contains a non-object entry");
		}
		const nodes = Array.isArray(violation.nodes) ? violation.nodes : [];
		const targets = [];
		for (const node of nodes) {
			if (isPlainObject(node) && Array.isArray(node.target)) {
				targets.push(node.target.map(String).join(" "));
			}
		}
		axeFindings.push({
			id: typeof violation.id === "string" ? violation.id : "unknown",
			impact: typeof violation.impact === "string" ? violation.impact : null,
			help: typeof violation.help === "string" ? violation.help : "",
			description: typeof violation.description === "string" ? violation.description : "",
			helpUrl: typeof violation.helpUrl === "string" ? violation.helpUrl : "",
			tags: Array.isArray(violation.tags) ? violation.tags.filter((t) => typeof t === "string") : [],
			nodeCount: nodes.length,
			targets,
		});
	}
}

const pa11yRaw = readJsonReport(pa11yPath, "pa11y");
if (!Array.isArray(pa11yRaw)) {
	fail("pa11y report must be a JSON array");
}
if (pa11yStatus === 2 && pa11yRaw.length === 0) {
	fail("pa11y exited with status 2 but reported no issues");
}

const pa11yFindings = [];
let pa11yErrors = 0;
let pa11yWarnings = 0;
let pa11yNotices = 0;

for (const item of pa11yRaw) {
	if (!isPlainObject(item) || typeof item.code !== "string" || typeof item.message !== "string") {
		fail("pa11y report contains an invalid issue entry");
	}
	const issueType = typeof item.type === "string" ? item.type : "error";
	if (issueType === "error") {
		pa11yErrors += 1;
	} else if (issueType === "warning") {
		pa11yWarnings += 1;
	} else if (issueType === "notice") {
		pa11yNotices += 1;
	}
	pa11yFindings.push({
		code: item.code,
		type: issueType,
		message: item.message,
		selector: typeof item.selector === "string" ? item.selector : "",
		context: typeof item.context === "string" ? item.context : "",
		runner: typeof item.runner === "string" ? item.runner : "",
	});
}

const report = {
	url: stripCredentials(targetUrl),
	status: "complete",
	engines: {
		axe: {
			status: "ok",
			tags: axeTagsRaw.split(","),
			testedUrls: axeTestedUrls,
			violationCount: axeFindings.length,
			incompleteCount: axeIncompleteCount,
			incompleteRules: axeIncompleteRules,
			passCount: axePassCount,
		},
		pa11y: {
			status: "ok",
			standard: pa11yStandard,
			issueCount: pa11yFindings.length,
			errorCount: pa11yErrors,
			warningCount: pa11yWarnings,
			noticeCount: pa11yNotices,
		},
	},
	summary: {
		totalFindings: axeFindings.length + pa11yFindings.length,
		axeViolations: axeFindings.length,
		pa11yIssues: pa11yFindings.length,
		automatedChecksOnly: true,
		manualChecksPending: ["keyboard", "zoom", "contrast", "screen-reader"],
	},
	findings: {
		axe: axeFindings,
		pa11y: pa11yFindings,
	},
};

const output = JSON.stringify(report, null, 2) + "\n";
if (outDir) {
	try {
		fs.copyFileSync(axePath, path.join(outDir, "axe.json"));
		fs.copyFileSync(pa11yPath, path.join(outDir, "pa11y-report.json"));
		fs.writeFileSync(path.join(outDir, "summary.json"), output, "utf8");
	} catch {
		for (const name of ["axe.json", "pa11y-report.json", "summary.json"]) {
			try {
				fs.rmSync(path.join(outDir, name), { force: true });
			} catch {}
		}
		fail("could not write reports to --out-dir");
	}
}
process.stdout.write(output);
' -- "$axe_json" "$pa11y_json" "$pa11y_status" "$url" "$out_dir" "$axe_tags" "$pa11y_standard"
