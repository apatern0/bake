# Custom Flows

A *flow* is a directory of scripts and template files that implement a particular step. Built-in
flows are provided for the `vrf`, `impl`, `tmr` and `regression` steps and are loaded
automatically. Custom flows let you replace or extend any of these, or supply scripts for a
custom step.

## What a Flow Contains

A flow directory typically contains:
- A main entry-point script (e.g. `run.py` or `run.sh`) — the file that *bake* executes.
- Template variants of scripts with a `.tpl` extension (e.g. `run.py.tpl`) — *bake* expands
  `$BAKE_XYZ` tokens in these files before executing.
- Any additional helper scripts, config files, or data needed by the flow.

A step runs its flow straight from the flow's directory: on every run, *bake* expands the `.tpl`
files into the work directory and executes the entry point there, and never writes to the flow
itself. A fix to the flow, or a *bake* upgrade for a built-in one, reaches every block using it.

## Customising a Flow for One Block

`-p` copies the flow of a recipe's last step into the project, for the block to customise:

```
bake alu impl -p            # flow/alu/impl/
bake alu vrf -t t -p        # flow/alu/vrf/t/          (the RTL simulation of test t)
bake alu impl-vrf -t t -p   # flow/alu/impl-vrf/t/     (its gate-level simulation)
```

From then on that step runs the copy; the other steps, and the other recipes, keep running
their flows. The copy is yours: edit it, commit it with the project. Edits take effect on the
next run (and re-run the step); an untouched copy runs exactly like the flow, so populating one
re-runs nothing. `-p` copies nothing else: not the recipe's earlier steps (`impl` for `impl-vrf`),
which have flow directories of their own, nor the dependencies'.

`-p` also writes `.bake_flow.json` into the copy: the flow it was copied from, a digest of the
flow's files, the *bake* version and — when the flow is in a git repository — the commit and
whether the flow had uncommitted changes. Commit it with the copy. When the flow changes later,
every run of the step warns, and says what to do:

```
[bake] WARNING  Flow 'builtin_vrf_flow' has changed since its copy in .../flow/alu/vrf/t was populated (commit 3f2a9c1d04be).
[bake] WARNING     What changed: git -C /path/to/bake diff 3f2a9c1d04be -- bake/builtin/vrf/flow
[bake] WARNING     Merge the changes into the copy, then run `bake alu vrf -t t -p` to record it as up to date.
[bake] WARNING     `bake alu vrf -t t --update-flow` does the merge.
```

A copy that was never edited is reported as such: delete it, and the step runs the updated flow.
To upgrade an edited copy, run `--update-flow`:

```
bake alu impl --update-flow
```

It runs nothing. For each file it compares three versions: the *base* (the flow's file at the
commit recorded in `.bake_flow.json`), the *copy* and the flow *now*:

| Base vs copy | Base vs flow now | Action |
|---|---|---|
| same | different | the flow's file replaces the copy's |
| different | same | the copy's file is kept |
| different | different | three-way merge into the copy (`git merge-file`); conflict markers where it cannot |
| file not in the base | | the copy's own file is kept |
| same | removed from the flow | removed from the copy |
| different | removed from the flow | kept, and reported |
| not in the base or the copy | added to the flow | added to the copy |

It prints what it did to each file and exits non-zero while a file has conflicts (resolve the
markers in the copy). Binary files changed on both sides cannot be merged: they are reported as
conflicts and left as they are. Without conflicts the copy is then recorded as based on the flow as it is now. With conflicts it is not: resolve the markers in the copy, then run `-p` to record it (running `--update-flow` again before would merge the markers).
It needs a record with a git commit and no uncommitted changes in the flow it was made from,
and that commit in the flow's repository; otherwise it refuses and says why (merge by hand
then, and run `-p`). A flow that has uncommitted changes now is merged as it is, and the record says so.

Keep the changes of a block in files of the copy's own, and the upgrade has nothing to merge.

`-p` on an existing copy leaves its files as they are and records it as based on the flow as it
is now, which is how a merge by hand is acknowledged (and how a copy made by an older *bake*,
which has no record, starts being tracked). To start over from the flow, delete the copy and run
`-p` again. `-c` and `-r` only touch the work directory.

## Registering a Flow

Register a flow by constructing a `FlowSpec` object in a manifest. The `flow()` function in the
public API is an alias for `FlowSpec`:

```python
from bake import flow

flow(
    name    = "my_sim_flow",
    desc    = "Wrapper around a custom simulator script",
    run_cmd = "run.sh",          # entry point inside the flow directory
    dir     = "flows/my_sim",    # path to the flow directory (relative to manifest)
    simulators = [
        ("icarus",  "Icarus Verilog"),
        ("xcelium", "Cadence Xcelium"),
    ],
)
```

`FlowSpec` fields:

| Field | Description |
|-------|-------------|
| `name` | Unique flow identifier. Used to select the flow from `config.<step>.flow`. |
| `desc` | Human-readable description (optional). |
| `dir` | Path to the flow directory. Defaults to `<manifest_dir>/flow` if omitted. |
| `run_cmd` | Entry-point script name inside the flow directory. Default: `"run.py"`. See [the entry point](#the-entry-point). |
| `simulators` | List of `(name, description)` tuples declaring supported simulators. Used by the `vrf` step. |
| `corners` | List of `(name, description)` tuples declaring supported process corners. Used by the `impl` step. |
| `simulation_frameworks` | List of `(name, description)` tuples for supported verification frameworks. |
| `tpl_defaults` | Default values for the flow options the flow's scripts reference (see below). |
| `output_data` | A function `(step, data) -> data` that extends or replaces what the step hands on (see [below](#extending-what-the-step-hands-on)). |

### The entry point

*bake* runs `run_cmd` in the step's work directory. A Python entry point (`.py`) whose shebang
leaves the interpreter to `PATH` (`#!/usr/bin/env python3`, or no shebang) runs with *bake*'s own
interpreter: the one *bake* is installed in, with the packages a flow imports, whichever
`python3` comes first on `PATH`. A shebang naming an interpreter is obeyed, and any other entry
point is executed as it is, so it needs a shebang and, when it is not a template, the executable
bit.

Keep the shebang generic rather than writing an interpreter's path into it: a flow copied into a
project with `-p` is committed there, and a path would tie it to one machine.

## Connecting a Flow to a Step

Each built-in step has a `default_flow` that it uses automatically. To replace the default flow
for a built-in step, set `config.<step>.flow` in the manifest:

```python
config.vrf.flow = "my_sim_flow"
```

For a custom step, set `default_flow` as a class attribute:

```python
class MyStep(Step):
    name         = "mystep"
    default_flow = "my_flow"
```

The user can always override the flow from the manifest:

```python
config.mystep.flow = "another_flow"
```

## Template Expansion

Any file in the flow directory with a `.tpl` extension is treated as a template. *bake* reads the
`.tpl` source, substitutes all `$BAKE_XYZ` and `${BAKE_XYZ}` tokens, and writes the result to a
file of the same name without the `.tpl` extension in the step work directory.

Only `$BAKE_...` tokens (upper case, digits and underscores) are placeholders. Every other `$` —
a Tcl or shell variable, `${x}`, `$1` — is copied as it is, so scripts need no escaping. `$$`
still yields a single `$`, for templates written against earlier versions. Use the braced form
when a placeholder is followed by a letter, digit or underscore: `${BAKE_TOP}_tb`. A `$BAKE_`
token nobody defines is an error naming the file and the variable.

See [Configuration](configuration.md) for the full list of built-in template variables.

## Full Example: Custom Simulation Flow

This example replaces the built-in `vrf` flow with a custom shell script wrapper that runs
Icarus Verilog and post-processes the output.

### Project layout

```
my_project/
├── manifest
├── rtl/
│   └── my_block.v
├── vrf/
│   └── my_test.v
└── flows/
    └── icarus_custom/
        ├── run.sh.tpl
        └── post_process.py
```

### `flows/icarus_custom/run.sh.tpl`

```bash
#!/bin/bash
set -e
mkdir -p output

# Compile
iverilog \
    -o output/sim.out \
    -DSIM $BAKE_SIM_DEFINES \
    $BAKE_SIM_FILES

# Simulate
vvp output/sim.out 2>&1 | tee output/sim.log

# Post-process
python3 "$(dirname "$0")/post_process.py" output/sim.log
```

The `.tpl` suffix is stripped after expansion — *bake* executes `run.sh` (not `run.sh.tpl`).

### `manifest`

```python
from bake import block, test, flow

# Register the custom flow
flow(
    name    = "icarus_custom_flow",
    desc    = "Custom Icarus Verilog flow with post-processing",
    run_cmd = "run.sh",
    dir     = "flows/icarus_custom",
    simulators = [("icarus", "Icarus Verilog")],
)

# Tell the vrf step to use this flow instead of the default
config.vrf.flow = "icarus_custom_flow"

block(
    name="my_block",
    top="my_block",
    rtl_files=["rtl/my_block.v"],
)

test(
    name="my_test",
    target="my_block",
    vrf_files=["vrf/my_test.v"],
    default_sim="icarus",
)
```

### Usage

```
$ bake my_block vrf
[bake] INFO     Running vrf on block my_block
[bake] INFO     Flow: 'icarus_custom_flow' from /path/to/project/flows/icarus_custom
...
```

The custom `run.sh` is expanded and executed from the step work directory on every invocation.
Editing it in `flows/icarus_custom` changes it for every block using the flow; to change it for one
block only, copy it with `bake my_block vrf -p` (see
[Customising a Flow for One Block](#customising-a-flow-for-one-block)).

## Flow-Specific Options

A flow's scripts often need knobs that are neither design data nor step configuration: a
utilisation target, the metal layers to place pins on, a linter's rule set. Each such option is
a template variable `$BAKE_FLOW_OPT_<NAME>`. The flow declares its defaults in `tpl_defaults`
and a project overrides them per step in `config.<step>.flow_options`; the name is upper-cased
for the template and list values are space-joined:

```python
# flow manifest
flow(
    name="my_pnr",
    run_cmd="run.sh",
    tpl_defaults={"core_utilization": 30, "pin_layers": ["met2", "met3"]},
)

# project manifest
config.impl.flow_options = {"core_utilization": 45}
```

```sh
# run.sh.tpl
openroad -exit pnr.tcl -util $BAKE_FLOW_OPT_CORE_UTILIZATION -pins "$BAKE_FLOW_OPT_PIN_LAYERS"
```

A dict option expands to one variable per key — `tie_cells={"HI": ("conb_1", "HI")}` gives
`$BAKE_FLOW_OPT_TIE_CELLS_HI` — and a project's dict merges into the flow's default dict key by
key, so keys the project leaves out keep their defaults.

An option that has neither a default nor a project value is undefined, and a template that
references it fails at expansion, so give every option the flow references a default.
Simulator-specific options for a test belong in the test's `vrf_options` (they reach the
built-in flow as `$BAKE_SIM_OPTIONS`), not in `flow_options`.

## Extending What the Step Hands On

A step hands on its data to the next step of the recipe and to the blocks that include it: the
`impl` step, for example, hands on the netlist, the abstract and the timing models it declares.
A flow that writes more than its step declares — a library of the block's layouts beside the
abstract, say — hands it on with `output_data`, a function that gets the step and the data it
hands on and returns that data, extended or replaced:

```python
def _with_library(step, data):
    """In "library" mode the flow also writes output/<top>_lib/: hand it on with the abstract."""
    if step.flow_options["mode"] == "library":
        data.layout_info += " " + str(step.outputdir / f"{data.top}_lib")
    return data

flow(name="my_pnr", tpl_defaults={"mode": "abstract"}, output_data=_with_library)
```

- **It runs while the recipe is elaborated**, before the step runs: it decides from what is known
  then — `step.flow_options` (the flow's `tpl_defaults` overlaid with
  `config.<step>.flow_options`), `step.outputdir`, `step.config`, the data — never from what a
  run wrote.
- **What it adds under `step.outputdir` is an output of the step**, file or directory: a run that
  does not leave it fails, and the step runs again when it goes missing.
- **A release takes it like the step's own files.** A directory in `layout_info` is a library of
  layouts, copied whole into the release's `lef/` (see [Release format](release_format.md)).
- It returns data of the kind the step produces; returning nothing is an error.

## Sharing Flows Across Projects

Flows can live in a shared location and be referenced by an absolute path or an environment
variable:

```python
import os

flow(
    name = "shared_sim_flow",
    dir  = os.environ["SHARED_FLOWS_DIR"] + "/sim_flow",
)
```

Setting `config.bake.file_copy_method = "symlink"` makes *bake* symlink the flow skeleton
instead of copying it, which is useful for read-only shared flow installations where the user
should always run the latest version without a local copy.

## Keeping Data Across Blocks: `scratch_dir()`

A flow sometimes makes something that is no block's own and that every block's run reuses: a
technology library converted for the tools, a compiled simulation library. `scratch_dir(name)`
claims a directory of the output directory for it, beside the blocks' work directories, and
returns its path:

```python
# the manifest of a tool's flows, which projects load()
from bake import scratch_dir

config.bake.tpl_dict["BAKE_PDK_CACHE"] = scratch_dir("pdk_cache")
```

The flows get `<output_dir>/pdk_cache` (`config.bake.output_dir`), or `work/pdk_cache` beside
the top manifest when it is unset; *bake* does not create it. The path is taken when it is
used (`str()`, `open()`, `Path()`, a template variable), so it follows an `output_dir` set
after the call, by a later manifest or by `-o bake.output_dir=...`.

The output directory holds one directory per design, named after it, so each name is claimed
once: by a design, or by one `scratch_dir()` call. A block named `pdk_cache` in the project
above is an error, whether it is declared before the call or after, and so is a second
`scratch_dir("pdk_cache")`; the message says where both claims are. A name is one path
component.

## Reading the Variables from a Script: `bake_vars.json`

Pasting `$BAKE_XYZ` into a script works for Tcl and shell, but a value containing a quote or a
path with a space breaks a script that puts it in a string literal and splits it. So on every
run *bake* also writes all template variables to `bake_vars.json` in the step's work directory
— the same values, with lists kept as lists — and hands the flow its absolute path in the
`BAKE_VARS` environment variable. A Python entry point reads them from there; the built-in
`run.py` scripts do:

```python
#!/usr/bin/env python3
import json
import os
import subprocess
import sys

with open(os.environ.get("BAKE_VARS", "bake_vars.json")) as f:
    V = json.load(f)

cmd = [V["BAKE_SIM_SIMULATOR"]] + [f"+define+{d}" for d in V["BAKE_SIM_DEFINES"]] + V["BAKE_SIM_FILES"]
sys.exit(subprocess.run(cmd).returncode)
```

The file is a plain `{"BAKE_XYZ": value}` object. A variable that is a list in *bake* (file
lists, options, defines) is a JSON list there and space-joined in `.tpl` files; a dict is a JSON
object in both.

## Elaborating the Top and Naming the Design

A block may set its top's parameters and name the design its implementation writes
([Parameters and Cell](manifest_design_model.md#parameters-and-cell)). A flow that elaborates
the top reads `$BAKE_TOP` (the module) and `$BAKE_TOP_PARAMETERS` (the values to set, `{}`
when none), and names everything it writes after `$BAKE_CELL`: the netlist's top module, the
LEF macro, the Liberty cell, the layout's cell, the output files the step expects
(`output/<cell>.v`, ...). With neither set, `$BAKE_CELL` is `$BAKE_TOP` and the dict is empty,
so a flow written this way serves every block. A simulation flow sets
`$BAKE_SIM_TOP_PARAMETERS` on `$BAKE_SIM_TOP`; *bake* fills it only when the block's top is the
simulation's.

```python
with open(os.environ["BAKE_VARS"], encoding="utf-8") as f:
    V = json.load(f)
top, cell = V["BAKE_TOP"], V["BAKE_CELL"]
with open("parameters.ys", "w") as script:       # a Yosys script the synthesis sources
    for name, value in V["BAKE_TOP_PARAMETERS"].items():
        value = f'"{value}"' if isinstance(value, str) else int(value) if isinstance(value, bool) else value
        script.write(f"chparam -set {name} {value} {top}\n")
    if cell != top:
        script.write(f"rename {top} {cell}\n")  # once synthesised
```

A `bool` is usually written `1`/`0` and a `str` as a string literal; the flow decides, since
only it knows its tool's syntax.

## Processes and Interrupts

A flow does not pass interrupts on to the tools it starts: *bake* sends them to every process
of the step, wherever it went, and ends those still running when the flow's script exits (see
[Interrupting bake](cli.md#interrupting-bake)). A flow that wants to clean up when interrupted
traps the signal, and has `config.bake.kill_grace` seconds, after its script exits, for the
processes it leaves to stop.

## Reporting a Run: `summary.json`

A flow may describe how its run went in `summary.json`, in the step's work directory. A
[sweep](manifest_design_model.md#sweeps) tabulates what its variants' runs wrote there; any other
tool can read it the same way. Every key is optional:

```json
{"status": "completed",
 "stage": "signoff",
 "error": "",
 "metrics": [{"name": "density", "label": "Density", "value": 92.7, "unit": "%"},
             {"name": "wns", "label": "Setup WNS", "value": -1.12, "unit": "ns"}],
 "notes": ["worst path: data_i[3] -> data_o[6]"],
 "inspect": [{"what": "database", "command": "my_tool -gui", "then": "load db/final"}]}
```

| Key | Description |
|-----|-------------|
| `status` | How the run ended, in the flow's words |
| `stage` | How far the run got: its last stage, or the stage that failed |
| `error` | The first error worth reading, for a run that failed |
| `metrics` | The numbers to compare runs by, in the order to show them: `name` (the column's key), `label`, `value`, `unit` |
| `notes` | Anything else worth a line: the worst path, a warning |
| `inspect` | How to look into the run: `what`, a `command` to run in the work directory, and `then`, what to do once it runs |

Write it as the run goes, so that a run that fails still reports how far it got. The built-in
vrf flow writes one in the test's directory: whether the test passed, the seed, and the
simulator output to read.

## Writing a Lint Flow

The [lint](manifest_design_model.md#linting-a-block) step hands its flow the block's sources and
the rule, setup and waiver files for the block (see
[Configuration](configuration.md#built-in-variables-lint-step)). A flow for another tool:

- reads, among the rule, setup and waiver files, those of its tool's format, picked by suffix,
  and lists the others in its report as not read, without failing: they are another flow's;
- reads the rules before the analysis, the setup once the design is elaborated and the waivers
  once the checks are known, where its tool has such stages;
- writes `lint.md` in `$BAKE_LINT_OUTDIR`, the findings for a person to read, and
  [`summary.json`](#reporting-a-run-summaryjson) in `$BAKE_LINT_WORKDIR`, with its counts as
  `metrics`;
- exits nonzero on an error no waiver covers, and with `$BAKE_LINT_STRICT` on a warning too, and
  when its tool did not run to its report.

Options of the tool that a project chooses (which of its checks run, how long a proof may take)
are the flow's options (`tpl_defaults`, `config.lint.flow_options`). The built-in flow,
`bake/builtin/lint/flow/verilator/run.py`, is the example to start from.

## Writing a Timing Flow

The [sta](manifest_design_model.md#static-timing) step hands its flow the netlist, the parasitics
and the constraints of an implemented block (see
[Configuration](configuration.md#built-in-variables-sta-step)): `$BAKE_STA_BLOCKS` has one entry,
and `$BAKE_DESIGN_VERILOG_FILES` is empty. When the latter is not, the design is a
[top in RTL](manifest_design_model.md#timing-a-top-and-its-blocks) and `$BAKE_STA_BLOCKS` has the
blocks it includes. A flow for another tool:

- declares its `corners`: those the step analyses unless `config.sta.corners` names them;
- times every corner of `$BAKE_STA_CORNERS` for setup and hold with the derates of
  `$BAKE_STA_DERATES`, the clocks propagated;
- for a top, elaborates it and gives its wires the capacitance of `$BAKE_STA_NET_CAPS` for the pins they reach;
- sources the files of `$BAKE_STA_SCRIPTS` last, once its results are written;
- writes `sta.json` in `$BAKE_STA_OUTPUT` and
  [`summary.json`](#reporting-a-run-summaryjson) in `$BAKE_STA_WORKDIR`, whose `status` is `failed`
  when any check is violated, the transition and capacitance limits included, and `passed`
  otherwise;
- exits nonzero when its tool failed, and when a corner has no setup or no hold path to check: such
  a run shows no violation, and is no verdict. Failing timing exits zero.

```json
{"views": {"SS": {"setup": {"wns": -0.13, "tns": -0.21, "failing": 2},
                  "hold": {"wns": 0.05, "tns": 0.0, "failing": 0},
                  "max_transition": {"wns": null, "failing": 0},
                  "max_capacitance": {"wns": null, "failing": 0}}}}
```

`wns` is the worst slack in ns (pF for the capacitance), met or not; for a limit it may be `null`
when nothing violates it. A flow may add keys of its own. The built-in flow,
`bake/builtin/sta/flow/opensta/run.py`, is the example to start from.

## Writing a Sweep Flow

The [sweep](manifest_design_model.md#sweeps) step hands its flow every variant ready to start, in
`BAKE_SWEEP_RUNS` (see [Configuration](configuration.md#built-in-variables-sweep-step)), and the
flow starts each variant's `command` in a directory of its own (the command ends with
`-o bake.output_dir=.`, so that directory holds the variant's work directories), and exits
nonzero when one fails. Keep the directories between runs, so that a variant whose inputs did
not change is up to date. The built-in flow, `bake/builtin/sweep/flow/local/run.py`, is the
example to start from for another engine: it also shows how the report is built from each run's
`summary.json`, at `<directory>/<block>/<recipe>/summary.json`.

## Writing a Publish Flow

The `publish` step (`bake <block> impl-publish`, see [Releases](#releases-a-block-for-others))
writes the release itself, after its flow. The flow is where a project checks a block before it
is released, and adds what the block's data does not carry. It gets, in `bake_vars.json`,
`BAKE_PUBLISH_LIBDATA` (the block's views, absolute paths, its libraries and its macros: the
netlist's directory is the impl run's), `BAKE_PUBLISH_ROOT`, `BAKE_PUBLISH_VERSION` and
`BAKE_PUBLISH_LABEL` (where the release goes), `BAKE_PUBLISH_PROJECT` (the project and its
options) and `BAKE_PUBLISH_RECIPE`. It leaves in its `output/`

| Path | Content |
|---|---|
| `checks.json` | The results of its checks (DRC, LVS, timing, read from the impl run's reports): `{check: {"status": "pass" \| "fail" \| "skipped", "value": ..., "report": "reports/<file>"}}` |
| `stream/` | The layout (GDS, OASIS) |
| `lvs/` | The netlist LVS compared the layout with (CDL, SPICE) |
| `reports/` | Reports to keep in the release |

and exits with `0`. A failing check does not stop the publish: the release records it, and the
projects that use the release decide whether they accept it. A flow that exits non-zero stops
it. What an earlier run left in those paths is removed before the flow starts.

The built-in flow adds nothing; set `config.publish.flow` to a flow of your own for the rest.
An external block is always published with the built-in flow: there is no impl run to check.

### Releases: a block for others

`bake <block> impl-publish -o publish.root=<release root>` saves the implemented block as a
[release](release_format.md) under `<root>/<project>/<block>/<version>/`, read-only; a parent
then includes it with `{"<block>": "release"}` (see
[Releases](manifest_design_model.md#releases)). The version is `config.publish.name`, or
`<date>-<commit>` (`-dirty` with uncommitted changes, which go into the release's
`reports/git.diff`), or `<date>-<time>` outside git. Publishing a version that exists is
refused.

## Writing a Regression Flow

The [regression](manifest_verif_model.md#regressions) step leaves its flow one job: being the
engine that starts the runs, be it a batch system, a regression manager or the machine *bake*
runs on. The step hands the flow every run ready to start, in `BAKE_REGRESSION_RUNS` (see
[Configuration](configuration.md#built-in-variables-regression-step)), and the flow

1. starts each run's `command` in a directory of its own. The command ends with
   `-o vrf.run_dir=.`, so that directory becomes the test's work directory, while the runs
   share the simulation builds;
2. exits nonzero when a run fails, that is, when a command exits nonzero.

The rest is the flow's to choose: how many runs at a time, where their directories are (`name`,
`<block>/<test>/<run>`, is unique in the regression), how it reports them. A run whose `seed`
is `null` lets *bake* draw a seed, which it prints as `Simulation seed: <n>`; `bake <block>
<recipe> -t <test>` with the run's `options` and `-o vrf.seed=<n>` repeats the run.

A flow that starts the runs one after the other, `flows/serial/run.py`:

```python
#!/usr/bin/env python3
import json
import os
from pathlib import Path
import subprocess
import sys

with open(os.environ["BAKE_VARS"], encoding="utf-8") as f:
    V = json.load(f)

failed = 0
for run in V["BAKE_REGRESSION_RUNS"]:
    run_dir = Path("runs") / run["name"]
    run_dir.mkdir(parents=True, exist_ok=True)
    with open(run_dir / "run.log", "w", encoding="utf-8") as log:
        code = subprocess.run(run["command"], cwd=run_dir, stdout=log, stderr=subprocess.STDOUT,
                              check=False).returncode
    print(f"{run['name']}: {'passed' if code == 0 else 'failed'}", flush=True)
    failed += code != 0
sys.exit(1 if failed else 0)
```

```python
# manifest
flow(name="serial_regression", dir="flows/serial")
config.regression.flow = "serial_regression"
```

On a batch system, the flow submits each command as a job with the run's directory as the
job's working directory (Slurm's `sbatch --chdir`, LSF's `bsub -cwd`) and waits for the jobs.
The command starts the *bake* installation and the project the regression runs from, by their
paths, in the job's environment: the hosts that run the jobs need them, and the simulators, at
the same paths. The flow's own settings, a queue say, are
[flow options](#flow-specific-options).
