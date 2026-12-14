#!/usr/bin/env python3
# Copyright 2026 Andrea Paterno'
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The built-in lint flow: Verilator's lint (verilator --lint-only).

It reads the Verilator configuration files (.vlt) among the rule, setup and
waiver files, in that order and ahead of the sources (Verilator 5.022, for one,
applies a .vlt file only to the files read after it), and lists the others in
lint.md as not read. A module of $BAKE_LINT_BBOX is still elaborated, but no
warning in the files that define it is reported (lint_off -file). Every warning is on
($BAKE_FLOW_OPT_ALL_WARNINGS, -Wall) and none stops the run (-Wno-fatal):
the flow judges the findings itself. It fails on an error, with
$BAKE_LINT_STRICT on a warning too.

It writes, in $BAKE_LINT_OUTDIR: lint.md, lint.log (Verilator's output),
files.f (what Verilator read) and waivers.vlt, a waiver for each warning
reported, to copy from (--waiver-output); in $BAKE_LINT_WORKDIR,
summary.json. Standard library only."""

import collections
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

with open(os.environ["BAKE_VARS"], encoding="utf-8") as _f:
    V = json.load(_f)

OUT = V["BAKE_LINT_OUTDIR"]
TOP = V["BAKE_TOP"]

# %Warning-UNUSEDSIGNAL: file.sv:6:15: Signal is not used: 'wide'
# %Error: file.sv:3:1: syntax error, ...
FINDING = re.compile(r"^%(Error|Warning)(?:-([A-Za-z0-9_]+))?: (.*)$")
LOCATION = re.compile(r"^(\S+?):(\d+):(?:\d+:)? ?(.*)$")
INSTANCE = re.compile(r"^\s*: \.\.\. note: In instance '?([^']*)'?")
# Verilator's closing line on a failed run: not a finding of its own
EXITING = re.compile(r"^Exiting due to \d+ ")


def log(message: str) -> None:
    print(f"[lint] {message}", flush=True)


def write_summary(summary: dict) -> None:
    with open(os.path.join(V["BAKE_LINT_WORKDIR"], "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)


def define(text: str) -> str:
    return f"+define+{text}"


def parameter(name: str, value) -> str:
    """-G<name>=<value>: a bool is 1 or 0, a string a string literal."""
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, str):
        value = '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')
    return f"-G{name}={value}"


def module_files(modules, files) -> dict:
    """{module: file defining it} for the modules found in files."""
    wanted = set(modules)
    found = {}
    pattern = re.compile(r"^\s*(?:module|macromodule)\s+(?:automatic\s+|static\s+)?([A-Za-z_]\w*)", re.M)
    for path in files:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        for name in pattern.findall(text):
            if name in wanted and name not in found:
                found[name] = path
    return found


def write_inputs() -> tuple:
    """(files.f, the .vlt files read, the files not read, bbox modules not found)."""
    os.makedirs(OUT, exist_ok=True)
    lines = [define(d) for d in V["BAKE_LINT_DEFINES"]]
    lines += [f"+incdir+{d}" for d in V["BAKE_LINT_INCDIRS"]]
    # Cell models and the netlists of implemented blocks are libraries:
    # only the modules the design uses are read
    lines += [f"-v {f}" for f in V["BAKE_LINT_LIB_FILES"] + V["BAKE_LINT_MACRO_FILES"]]
    lines += list(V["BAKE_LINT_RTL_FILES"])
    filelist = os.path.join(OUT, "files.f")
    with open(filelist, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    given = V["BAKE_LINT_RULES"] + V["BAKE_LINT_SETUP"] + V["BAKE_LINT_WAIVERS"]
    vlts = [f for f in given if f.endswith(".vlt")]
    not_read = [f for f in given if not f.endswith(".vlt")]

    sources = V["BAKE_LINT_RTL_FILES"] + V["BAKE_LINT_MACRO_FILES"] + V["BAKE_LINT_LIB_FILES"]
    bbox = module_files(V["BAKE_LINT_BBOX"], sources)
    missing = [m for m in V["BAKE_LINT_BBOX"] if m not in bbox]
    if bbox:
        path = os.path.join(OUT, "bbox.vlt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("`verilator_config\n")
            for module, source in bbox.items():
                f.write(f'// {module}\nlint_off -file "{source}"\n')
        vlts.append(path)
    return filelist, vlts, not_read, missing


def parse(output: str) -> list:
    """[{severity, tag, file, line, message, instance}] of Verilator's output."""
    findings = []
    for line in output.splitlines():
        m = FINDING.match(line)
        if m:
            severity, tag, rest = m.groups()
            if EXITING.match(rest):
                continue
            where = LOCATION.match(rest)
            finding = {"severity": severity.lower(), "tag": tag or "", "file": "", "line": 0,
                       "message": rest, "instance": ""}
            if where:
                finding.update(file=where.group(1), line=int(where.group(2)), message=where.group(3))
            findings.append(finding)
            continue
        m = INSTANCE.match(line)
        if m and findings and not findings[-1]["instance"]:
            findings[-1]["instance"] = m.group(1)
    return findings


def shorten(findings: list) -> str:
    """The directory the findings' files share, made relative to it."""
    files = [f["file"] for f in findings if os.path.isabs(f["file"])]
    if not files:
        return ""
    root = os.path.commonpath([os.path.dirname(f) for f in files])
    for f in findings:
        if os.path.isabs(f["file"]):
            f["file"] = os.path.relpath(f["file"], root)
    return root


def cell(text: str) -> str:
    return text.replace("|", "\\|")


def report(findings: list, problem: str, not_read: list, missing: list, root: str) -> list:
    counts = collections.Counter(f["severity"] for f in findings)
    failing = ("error", "warning") if V["BAKE_LINT_STRICT"] else ("error",)
    passed = not problem and not any(counts[s] for s in failing)
    lines = [f"# lint: {V['BAKE_BLOCK']} ({TOP}): {'PASSED' if passed else 'FAILED'}", "",
             f"Verilator: {counts['error']} error(s), {counts['warning']} warning(s).", ""]
    if problem:
        lines += [f"**{problem}** (lint.log)", ""]
    if root:
        lines += [f"Paths are relative to `{root}`.", ""]
    if not_read:
        lines += ["Not read (not a Verilator configuration file, .vlt):", ""]
        lines += [f"- `{f}`" for f in not_read] + [""]
    if missing:
        lines += [f"Black boxes not found in the sources: {', '.join(missing)}.", ""]
    for severity in ("error", "warning"):
        listed = [f for f in findings if f["severity"] == severity]
        if not listed:
            continue
        lines += [f"## {severity.capitalize()}s", "",
                  "| tag | count |", "|---|---|"]
        tags = collections.Counter(f["tag"] or "-" for f in listed)
        lines += [f"| {t} | {n} |" for t, n in tags.most_common()] + [""]
        lines += ["| tag | where | instance | message |", "|---|---|---|---|"]
        lines += [f"| {f['tag'] or '-'} | {f['file']}:{f['line']} | {f['instance']} | {cell(f['message'])} |"
                  for f in sorted(listed, key=lambda f: (f["tag"], f["file"], f["line"]))]
        lines.append("")
    if counts["warning"]:
        lines += ["`waivers.vlt` has a waiver for each warning, to copy into a waiver file "
                  "(config.lint.waivers) with its reason.", ""]
    return lines


def main() -> int:
    summary: dict = {"status": "running", "stage": "lint", "error": "", "metrics": [], "notes": []}
    write_summary(summary)
    if shutil.which("verilator") is None:
        summary.update(status="failed", error="verilator is not on PATH")
        write_summary(summary)
        log("ERROR\t verilator is not on PATH.")
        return 1

    filelist, vlts, not_read, missing = write_inputs()
    cmd = ["verilator", "--lint-only", "-Wno-fatal", "--top-module", TOP]
    if V.get("BAKE_FLOW_OPT_ALL_WARNINGS", True):
        cmd.append("-Wall")
    cmd += [parameter(k, v) for k, v in V["BAKE_TOP_PARAMETERS"].items()]
    cmd += ["--waiver-output", os.path.join(OUT, "waivers.vlt")]
    cmd += vlts + ["-f", filelist] + V["BAKE_LINT_OPTIONS"]
    log(" ".join(shlex.quote(c) for c in cmd))
    proc = subprocess.run(cmd, cwd=OUT, capture_output=True, text=True, errors="replace", check=False)
    output = proc.stdout + proc.stderr
    with open(os.path.join(OUT, "lint.log"), "w", encoding="utf-8") as f:
        f.write(output)

    findings = parse(output)
    root = shorten(findings)
    errors = [f for f in findings if f["severity"] == "error"]
    problem = ""
    if proc.returncode != 0 and not errors:
        problem = f"verilator exited with {proc.returncode} and reported no error"
    lines = report(findings, problem, not_read, missing, root)
    with open(os.path.join(OUT, "lint.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    counts = collections.Counter(f["severity"] for f in findings)
    failing = counts["error"] + (counts["warning"] if V["BAKE_LINT_STRICT"] else 0)
    passed = not problem and failing == 0
    first = errors[0] if errors else None
    summary.update(
        status="passed" if passed else "failed",
        error=problem or (f"{first['file']}:{first['line']}: {first['message']}" if first else ""),
        metrics=[{"name": "errors", "label": "Errors", "value": counts["error"], "unit": ""},
                 {"name": "warnings", "label": "Warnings", "value": counts["warning"], "unit": ""}],
        notes=[f"not read: {f}" for f in not_read] + [f"black box not found: {m}" for m in missing],
        inspect=[{"what": "report", "command": f"less {os.path.join(OUT, 'lint.md')}", "then": ""}],
    )
    write_summary(summary)
    for m in missing:
        log(f"WARNING\t black box {m} is in none of the sources.")
    log(f"{'PASSED' if passed else 'FAILED'}: {counts['error']} error(s), {counts['warning']} warning(s)"
        f"{' (warnings fail: strict)' if V['BAKE_LINT_STRICT'] and counts['warning'] else ''}"
        f"; report: {os.path.join(OUT, 'lint.md')}")
    if problem:
        log(f"ERROR\t {problem}: see {os.path.join(OUT, 'lint.log')}.")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
