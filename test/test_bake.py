# Copyright 2025 CERN
# Copyright 2026 Andrea Paterno'
# SPDX-License-Identifier: Apache-2.0
#
# This file is a modified version of a file from tmake
# (https://gitlab.cern.ch/tmake/tmake), developed at CERN and
# distributed under the Apache License, Version 2.0.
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

"""bake's test suite.

Every test runs the CLI in-process on one of the projects under
test/projects/ (see conftest.py); the projects are real manifests that can
be run by hand. Tests that need an EDA tool skip themselves when it is
missing.
"""

import csv
import importlib.metadata
import gzip
import json
import datetime
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import stderr
from bake.exceptions import BakeConfigError, BakeManifestError

# ---------------------------------------------------------------------------
# Skip markers
# ---------------------------------------------------------------------------

tmrg_required = pytest.mark.skipif(
    shutil.which("tmrg") is None,
    reason="tmrg not available"
)


def _sky130_available():
    """True when PDK_ROOT points at an open_pdks sky130 build (see test/pdk/fetch_sky130.sh)."""
    pdk_root = os.environ.get("PDK_ROOT")
    if not pdk_root:
        return False
    variant = os.environ.get("PDK", "sky130A")
    return (Path(pdk_root) / variant / "libs.ref" / "sky130_fd_sc_hd" / "lib").is_dir()


sky130_required = pytest.mark.skipif(
    not _sky130_available(),
    reason="PDK_ROOT does not point at an open_pdks sky130 build"
)

openroad_required = pytest.mark.skipif(
    shutil.which("yosys") is None or shutil.which("openroad") is None,
    reason="yosys or openroad not available"
)

iverilog_required = pytest.mark.skipif(
    shutil.which("iverilog") is None,
    reason="iverilog not available"
)

opensta_required = pytest.mark.skipif(
    shutil.which("yosys") is None or shutil.which("sta") is None,
    reason="yosys or OpenSTA not available"
)

verilator_required = pytest.mark.skipif(
    shutil.which("verilator") is None,
    reason="verilator not available"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def assert_in_stderr(capfd, string):
    assert string in stderr(capfd)


def assert_not_in_stderr(capfd, string):
    assert string not in stderr(capfd)


def assert_stderr(capfd, expect=(), expect_not=()):
    out = stderr(capfd)
    for item in expect:
        assert item in out
    for item in expect_not:
        assert item not in out


def vrf_run_sh(block="sample_target", test="sample_test", recipe="vrf"):
    """The expanded vrf run script: the stand-in flow echoes its template
    variables into it, so it shows what reached the flow."""
    return Path(f"work/{block}/{recipe}/{test}/run.sh").read_text()


# ===========================================================================
# Tests — basic CLI
# ===========================================================================

def test_no_manifest(bake, capfd):
    """Error and non-zero exit when no manifest is present."""
    assert bake.run()
    assert_in_stderr(capfd, "Manifest file not found")


def test_version_flag(bake, capfd):
    """--version prints the installed version and exits 0, manifest or not."""
    assert bake.run(["--version"]) == 0
    version = importlib.metadata.version("bake-eda")
    assert capfd.readouterr().out == f"bake {version}\n"


def test_dry_run_excludes_clean_restart_populate(bake, capfd, project):
    """-n with -c, -r or -p is a usage error; with -f it is fine."""
    project("sample")
    for flag in ("-c", "-r", "-p"):
        assert bake.run(["sample_target", "impl", "-n", flag]) == 2
        assert_in_stderr(capfd, "cannot be combined")
    assert not bake.run(["sample_target", "impl"])
    assert not bake.run(["sample_target", "impl", "-n", "-f"])
    assert_in_stderr(capfd, "would run:         sample_target impl  [forced]")


def test_empty_manifest(bake, capfd, project):
    """Empty manifest is valid — no error."""
    project("empty")
    assert not bake.run()
    assert_not_in_stderr(capfd, "Manifest file not found")


def test_manifest_dir_flag(bake, capfd, project):
    """The -m flag finds a manifest in the given directory."""
    os.chdir(project("empty").parent)
    assert not bake.run(["-m", "empty"])
    assert_not_in_stderr(capfd, "Manifest file not found")


def test_load_nonexist(bake, capfd, project):
    """Error when load()ing a non-existing path."""
    project("load_nonexist")
    assert bake.run()
    assert_in_stderr(capfd, "does not exist")


def test_unknown_manifest_field_rejected(bake, capfd, project):
    """A misspelled block() argument is an error rather than being dropped."""
    project("unknown_field")
    assert bake.run([])
    assert_stderr(capfd,
                  expect=["manifest:22: block(): unknown argument", "rtl_file", "did you mean", "rtl_files"],
                  expect_not=["Traceback"])
    assert bake.run(["-v"])
    assert_in_stderr(capfd, "Traceback")


def test_manifest_python_errors_reported_with_line(bake, capfd, project):
    """A NameError or SyntaxError in the manifest's own code is one line with
    the location; the traceback only with -v."""
    project("name_error")
    assert bake.run([])
    assert_stderr(capfd, expect=["manifest:20: NameError: name", "blok"], expect_not=["Traceback"])
    project("syntax_error")
    assert bake.run([])
    assert_stderr(capfd, expect=["manifest:20: SyntaxError"], expect_not=["Traceback"])


def test_spec_argument_coercions(bake, capfd, project):
    """A single string or a Path where a list is expected, and a single file
    per corner, are accepted; a missing layout_info entry is a warning."""
    project("coercions")
    assert not bake.run([])
    assert_in_stderr(capfd, "layout_info 'missing.lef' does not exist")
    from bake.context import context
    x, lib, e, t = context.blocks["x"], context.libs["l"], context.envs["e"], context.tests[0]
    assert [Path(f).name for f in x.rtl_files] == ["sample.v"]
    assert x.libs == ["l"] and [Path(f).name for f in x.sdc_files] == ["base.v"]
    assert [Path(f).name for f in lib.liberty_files["TT"]] == ["base.v"]
    assert lib.layout_info.endswith("rtl/leaf.v missing.lef") and lib.layout_info.startswith("/")
    assert [Path(f).name for f in e.vrf_files] == ["sample_tb.v"] and e.vrf_defines == ["X"]
    assert t.includes == ["e"]


def test_duplicate_block_raises(bake, capfd, project):
    """Registering two blocks with the same name raises a manifest error."""
    project("duplicate_block")
    assert bake.run([])
    assert_stderr(capfd, expect=["manifest:23: Redefinition of block dup"], expect_not=["Traceback"])


def test_broken_builtin_is_fatal(bake, capfd, project, monkeypatch):
    """A builtin step that fails to load stops bake instead of being skipped."""
    project("sample")
    import bake.loader as loader
    real_load = loader.load

    def load(path):
        if path.endswith("/builtin/tmr"):
            raise RuntimeError("boom")
        return real_load(path)

    monkeypatch.setattr(loader, "load", load)
    assert bake.run([]) == 1
    assert_in_stderr(capfd, "Failed to load builtin step 'tmr': boom")


def test_duplicate_test_raises(bake, capfd, project):
    """The same test name twice for one block is an error; the same name on
    another block is not."""
    project("duplicate_test")
    assert bake.run([])
    assert_in_stderr(capfd, "Redefinition of test t for block a")


def test_removed_bake_option_rejected(bake, capfd, project):
    """config.bake.vrf_simulator no longer exists; setting it is an error."""
    project("removed_option")
    assert bake.run([])
    assert_in_stderr(capfd, "config.bake has no attribute")


def test_step_config_typo_rejected(bake, capfd, project):
    """Assigning an attribute a builtin step's config does not declare is an
    error, not silently ignored."""
    project("config_typo")
    assert bake.run([])
    assert_stderr(capfd, expect=["config.vrf has no attribute", "simulater", "Known attributes: defines, delays, flow"])


def test_config_missing_section_is_attribute_error():
    """A missing section raises an AttributeError too, so hasattr() works."""
    from bake.context import context
    from bake.exceptions import BakeConfigError
    assert not hasattr(context.config, "no_such_section")
    assert getattr(context.config, "no_such_section", None) is None
    with pytest.raises(BakeConfigError):
        _ = context.config.no_such_section


# ===========================================================================
# Tests — step and block listing
# ===========================================================================

def test_builtin_steps_always_listed(bake, capfd, project):
    """The builtin steps always appear in the step listing; only they do."""
    project("flows_only")
    assert not bake.run()
    assert_stderr(capfd, expect=["- vrf", "- impl", "- tmr"], expect_not=["dummy"])


def test_blocks_listed(bake, capfd, project):
    """Blocks registered with block() appear in the listing."""
    project("sample")
    assert not bake.run()
    assert_in_stderr(capfd, "sample_target")


def test_target_alias_works(bake, capfd, project):
    """The target() function, the deprecated alias of block(), still works
    and warns where it is called."""
    project("target_alias")
    assert not bake.run()
    err = capfd.readouterr().err
    assert "my_block" in err
    assert err.count("manifest:21: target() is deprecated and will be removed in a future major release; "
                     "use block()") == 1


def test_block_without_rtl_files_not_listed(bake, capfd, project):
    """A block without rtl_files is valid metadata but not listed as runnable."""
    project("no_rtl")
    assert not bake.run([])
    assert_stderr(capfd, expect=["withrtl"], expect_not=["nortl"])


def test_lib_listed(bake, capfd, project):
    """A lib() definition appears in the -l library listing."""
    project("lib")
    assert not bake.run(["-l"])
    assert_in_stderr(capfd, "mylib")


def test_lib_cell_roles_reach_the_flow(bake, project):
    """The cell roles of a block's libraries (lib(cells=...)) reach its
    flows: a role's cells from every library, in the order the block names
    the libraries, each cell once; a tie keeps its output pin; a role no
    library fills is defined and empty."""
    project("lib_cells")
    assert not bake.run(["top", "impl"])
    tpl = json.loads(Path("work/top/impl/bake_vars.json").read_text())
    assert tpl["BAKE_CELLS_SITE"] == ["core"]
    assert tpl["BAKE_CELLS_FILLER"] == ["FILL4", "FILL1", "FILL8"]
    assert tpl["BAKE_CELLS_CLOCK_BUFFER"] == ["CKBUF2", "CKBUF1"]
    assert tpl["BAKE_CELLS_TIE_HI"] == ["TIEH"]
    assert tpl["BAKE_CELL_DATA"]["tie_lo"] == [{"name": "TIEL", "lib": "cells", "pin": "ZN"}]
    assert tpl["BAKE_CELL_DATA"]["clock_gate"] == [{"name": "ICG1", "lib": "more"}]
    assert tpl["BAKE_CELLS_IO_SITE"] == ["pad"]
    assert tpl["BAKE_CELLS_IO_FILLER"] == ["PFILL10", "PFILL1"]
    assert tpl["BAKE_CELLS_IO_RING_BREAK"] == ["BREAK"]
    assert tpl["BAKE_CELLS_DELAY"] == [] and tpl["BAKE_CELL_DATA"]["delay"] == []


@pytest.mark.parametrize("cells, message", [
    ('{"filer": "FILL1"}', "lib(): unknown argument 'cells.filer' (did you mean 'filler'?)"),
    ('{"tie_hi": "TIEH"}', "lib(): cells.tie_hi: "),
])
def test_lib_cell_roles_checked(bake, capfd, project, cells, message):
    """A role lib() does not know is refused with the closest known one; a
    tie needs its output pin."""
    project("lib_cells")
    Path("manifest").write_text(f"from bake import lib\nlib(name=\"cells\", cells={cells})\n")
    assert bake.run([])
    assert_stderr(capfd, expect=[message], expect_not=["Traceback"])


def test_custom_step_appears_in_listing(bake, capfd, project):
    """A step loaded via load() in the manifest appears in the step listing."""
    project("sample_check")
    assert not bake.run()
    assert_in_stderr(capfd, "- check")


def test_vcd_and_saif_files_accepted(bake, capfd, project):
    """vcd_files/saif_files take a file, a list or a corner dict; the plain
    forms become the "default" corner."""
    project("vcd_files")
    assert not bake.run([])
    from bake.context import context
    assert list(context.blocks["plain"].vcd_files) == ["default"]
    assert set(context.blocks["corners"].vcd_files) == {"tt", "ss"}
    assert context.blocks["corners"].vcd_files["ss"][0].endswith("rtl/base.v")
    assert context.blocks["corners"].saif_files["default"][0].endswith("rtl/base.v")
    # they reach the step data (dict(block.vcd_files) used to raise on a list)
    assert not bake.run(["corners", "impl"])


# ===========================================================================
# Tests — tab-completion cache
# ===========================================================================

def _cache_enabled(monkeypatch, tmp_run_dir):
    monkeypatch.delenv("BAKE_NO_CACHE")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_run_dir / "xdg"))
    return tmp_run_dir / "xdg" / "bake" / "completion_cache.json"


def test_completion_cache_written_and_read(bake, project, monkeypatch, tmp_run_dir):
    """A successful load stores the project's blocks, tests, steps and config
    keys under $XDG_CACHE_HOME; the completers read them back."""
    from bake import completion_cache
    cache_file = _cache_enabled(monkeypatch, tmp_run_dir)
    project("sample")
    assert not bake.run([])
    assert cache_file.is_file()
    assert not (cache_file.parent / "completion_cache.json.tmp").exists()

    completion_cache.load_from_file()
    assert "sample_target" in completion_cache.get_targets()
    assert completion_cache.get_tests("sample_target") == ["sample_test"]
    assert "vrf" in completion_cache.get_steps()
    assert "vrf.simulator" in completion_cache.get_config_keys()


def test_completion_cache_prunes_missing_directories(bake, project, monkeypatch, tmp_run_dir):
    """Entries whose directory is gone are dropped on the next store."""
    import json
    cache_file = _cache_enabled(monkeypatch, tmp_run_dir)
    project("sample")
    assert not bake.run([])
    gone = str(tmp_run_dir / "gone")
    data = json.loads(cache_file.read_text())
    data[gone] = {"targets_tests": {}, "config_keys": [], "steps": []}
    cache_file.write_text(json.dumps(data))
    assert not bake.run([])
    assert gone not in json.loads(cache_file.read_text())


def test_completion_cache_corrupt_file_ignored(bake, project, monkeypatch, tmp_run_dir):
    """A corrupt cache file is ignored and rewritten, never fatal."""
    from bake import completion_cache
    cache_file = _cache_enabled(monkeypatch, tmp_run_dir)
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("{not json")
    project("sample")
    completion_cache.load_from_file()
    assert completion_cache.get_targets() == []
    assert not bake.run([])
    completion_cache.load_from_file()
    assert "sample_target" in completion_cache.get_targets()


def test_completion_cache_disabled_by_env(bake, project, monkeypatch, tmp_run_dir):
    """BAKE_NO_CACHE suppresses all cache I/O (the fixture sets it)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_run_dir / "xdg"))
    project("sample")
    assert not bake.run([])
    assert not (tmp_run_dir / "xdg").exists()


# ===========================================================================
# Tests — custom steps
# ===========================================================================

def test_step_directory_loaded_like_builtin(bake, project):
    """A step laid out like a built-in one (manifest + flow/ next to it) is
    brought in with load(); its flow needs no dir= and it runs in a recipe."""
    project("sample_check")
    assert not bake.run(["sample_target", "check-vrf"])
    assert Path("work/sample_target/check/output/check_result.txt").is_file()


def test_step_defined_in_project_manifest(bake, project):
    """A Step subclass in the project manifest itself registers and runs."""
    project("inline_step")
    assert not bake.run(["sample_target", "nop"])
    assert Path("work/sample_target/nop/output/nop.txt").is_file()


def test_python_flow_runs_under_bakes_interpreter(bake, project, monkeypatch, tmp_path):
    """A .py flow runs with bake's own interpreter, not the python3 its shebang
    would find first on PATH (here one that fails)."""
    project("inline_step")
    fake = tmp_path / "fake-bin"
    fake.mkdir()
    (fake / "python3").write_text("#!/bin/sh\nexit 3\n")
    (fake / "python3").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    assert not bake.run(["sample_target", "py"])
    recorded = Path("work/sample_target/py/output/python.txt").read_text()
    assert Path(recorded).resolve() == Path(sys.executable).resolve()


def test_python_flow_naming_its_interpreter_keeps_it(bake, project, tmp_path):
    """A .py flow whose shebang names an interpreter runs with that one."""
    path = project("inline_step")
    interpreter = tmp_path / "own-python"
    interpreter.write_text("#!/bin/sh\nmkdir -p output\necho own > output/python.txt\n")
    interpreter.chmod(0o755)
    script = path / "py_flow" / "run.py"
    script.write_text(f"#!{interpreter}\n" + script.read_text().split("\n", 1)[1])
    assert not bake.run(["sample_target", "py"])
    assert Path("work/sample_target/py/output/python.txt").read_text() == "own\n"


def test_missing_outputs_listed_with_verbose(bake, capfd, project):
    """A step that runs because outputs are missing says how many at INFO, and
    lists them only with -v."""
    project("inline_step")
    assert not bake.run(["sample_target", "nop"])
    out = stderr(capfd)
    assert "Step 'nop' has 1 output file missing (-v lists it)." in out
    assert "nop/output/nop.txt" not in out
    assert not bake.run(["sample_target", "nop", "-c"])
    assert not bake.run(["sample_target", "nop", "-v"])
    assert "nop/output/nop.txt" in stderr(capfd)


def test_custom_step_incremental(bake, capfd, project):
    """A step is skipped on re-run when outputs are newer than sources."""
    project("sample_check")
    assert not bake.run(["sample_target", "check"])
    assert not bake.run(["sample_target", "check", "-v"])
    assert_in_stderr(capfd, "up-to-date")


def test_custom_step_force_reruns(bake, capfd, project):
    """-f causes re-execution even when outputs are up-to-date."""
    project("sample_check")
    assert not bake.run(["sample_target", "check"])
    assert not bake.run(["sample_target", "check", "-f", "-v"])
    assert_not_in_stderr(capfd, "up-to-date")


def test_custom_step_clean(bake, project):
    """-c removes the step's work directory."""
    project("sample_check")
    assert not bake.run(["sample_target", "check"])
    assert Path("work/sample_target/check/output/check_result.txt").exists()
    assert not bake.run(["sample_target", "check", "-c"])
    assert not Path("work/sample_target/check").exists()


def test_is_last_and_base_variables_in_custom_step(bake, project):
    """A custom step sees is_last set by the orchestrator and gets $BAKE_BLOCK
    and $BAKE_TOP from the base class without overriding build_tpl_dict."""
    project("sample_check")
    result = Path("work/sample_target/check/output/check_result.txt")
    assert not bake.run(["sample_target", "check"])
    assert result.read_text().strip() == "BLOCK=sample_target TOP=sample IS_LAST=True"
    assert not bake.run(["sample_target", "check-vrf", "-f"])
    assert result.read_text().strip() == "BLOCK=sample_target TOP=sample IS_LAST=False"


def test_check_post_failure_reported(bake, capfd, project):
    """check_post() failure is reported when a step exits 0 but produces no outputs."""
    project("sample_check")
    assert bake.run(["sample_target", "check", "-o", "check.flow=nothing"])
    assert_in_stderr(capfd, "did not produce all required files")


def test_flow_script_not_a_template_stays_executable(bake, project):
    """A flow file that is not a template keeps its mode in the work
    directory, so a plain run script can be executed."""
    project("sample_check")
    assert not bake.run(["sample_target", "check", "-o", "check.flow=plain_run"])
    assert os.access("work/sample_target/check/run.sh", os.X_OK)


# ===========================================================================
# Tests — up-to-date check
# ===========================================================================

def test_failed_step_is_not_up_to_date(bake, capfd, project, monkeypatch):
    """A step whose script fails after writing its outputs runs again next
    time instead of being reported up to date."""
    project("incremental")
    monkeypatch.setenv("CHECK_EXIT", "1")
    assert bake.run(["sample_target", "gen"])
    assert Path("work/sample_target/gen/output/gen.txt").is_file()
    assert not Path("work/sample_target/gen/.bake_stamp.json").exists()
    assert not bake.run(["sample_target", "gen", "-n"])
    assert_in_stderr(capfd, "would run:         sample_target gen  [last run did not complete]")
    monkeypatch.delenv("CHECK_EXIT")
    assert not bake.run(["sample_target", "gen"])
    assert_stderr(capfd, expect=["did not complete", "Step gen completed"], expect_not=["up-to-date"])
    assert not bake.run(["sample_target", "gen"])
    assert_in_stderr(capfd, "up-to-date")


def test_config_change_reruns_step(bake, capfd, project):
    """A different config value reaching the flow re-runs the step; the same
    value again does not."""
    project("incremental")
    assert not bake.run(["sample_target", "gen"])
    assert not bake.run(["sample_target", "gen", "-o", "gen.mode=fast"])
    assert_stderr(capfd, expect=["different configuration", "Step gen completed"])
    assert Path("work/sample_target/gen/output/gen.txt").read_text().strip() == "MODE=fast"
    assert not bake.run(["sample_target", "gen", "-o", "gen.mode=fast"])
    assert_in_stderr(capfd, "up-to-date")


def test_verbosity_does_not_rerun_step(bake, capfd, project):
    """-v and -i are not build inputs."""
    project("incremental")
    assert not bake.run(["sample_target", "gen"])
    assert not bake.run(["sample_target", "gen", "-v", "-i"])
    assert_in_stderr(capfd, "up-to-date")


def test_flow_script_change_reruns_step(bake, capfd, project):
    """Populating an untouched copy of the flow does not re-run the step;
    editing the copy does."""
    project("incremental")
    assert not bake.run(["sample_target", "gen"])
    assert not bake.run(["sample_target", "gen", "-p"])
    assert not bake.run(["sample_target", "gen"])
    assert_in_stderr(capfd, "up-to-date")
    script = Path("flow/sample_target/gen/run.sh.tpl")
    script.write_text(script.read_text() + "# edited\n")
    assert not bake.run(["sample_target", "gen"])
    assert_stderr(capfd, expect=["different flow scripts", "Step gen completed"])


def test_source_list_change_reruns_step(bake, capfd, project):
    """Removing a file from rtl_files re-runs the step even though the
    remaining files are untouched."""
    project("incremental")
    assert not bake.run(["sample_target", "gen"])
    manifest = Path("manifest")
    manifest.write_text(manifest.read_text().replace(', "../rtl/base.v"', ""))
    assert not bake.run(["sample_target", "gen"])
    assert_stderr(capfd, expect=["different source file list", "Step gen completed"])


def test_symlinked_source_change_detected(bake, capfd, project):
    """A source reached through a symlink is compared by its target's mtime."""
    project("incremental")
    assert Path("linked.v").is_symlink()
    assert not bake.run(["sample_target", "gen"])
    time.sleep(0.05)
    Path("../rtl/sample_tb.v").touch()
    assert not bake.run(["sample_target", "gen"])
    assert_stderr(capfd, expect=["Source files are newer", "linked.v", "Step gen completed"])


def test_impl_reruns_when_a_library_file_changes(bake, capfd, project):
    """The Liberty file of a library or macro is an input of impl, and a
    directory among the layout files is no trouble."""
    project("impl_libs")
    assert not bake.run(["top", "impl"])
    assert not bake.run(["top", "impl"])
    assert_in_stderr(capfd, "up-to-date")
    for changed in ("base.v", "leaf.v", "top.v"):   # lib Liberty, macro Liberty, macro layout
        time.sleep(0.05)
        Path("../rtl", changed).touch()
        assert not bake.run(["top", "impl"])
        assert_stderr(capfd, expect=["Source files are newer", changed, "Step impl completed"])


def test_up_to_date_step_still_checks_outputs(bake, capfd, project):
    """A skipped step's outputs are verified as if it had just run."""
    project("incremental")
    assert not bake.run(["sample_target", "gen"])
    assert not bake.run(["sample_target", "gen"])
    assert_in_stderr(capfd, "up-to-date")


# ===========================================================================
# Tests — vrf, impl and dummy steps and their recipes
# ===========================================================================

def test_sample_vrf(bake, capfd, project):
    project("sample")
    assert not bake.run(["sample_target", "vrf"])
    assert_not_in_stderr(capfd, "Error during bake operation: Non-zero return code")


def test_legacy_target_step_argument_rejected(bake, capfd, project):
    """Old-style 'target-step' combined argument is rejected with a clear error."""
    project("sample")
    assert bake.run(["sample_target-vrf"])
    assert_in_stderr(capfd, "Expected 'bake <block> <recipe>'")


def test_vrf_nonzero_exitcode(bake, capfd, project):
    """Non-zero exit code from the flow script is surfaced as a bake error."""
    project("sample")
    assert bake.run(["sample_target", "vrf", "-o", "vrf.flow=failing_vrf"])
    assert_in_stderr(capfd, "Error during bake operation: Non-zero return code")


def test_vrf_explicit_test(bake, project):
    project("sample")
    assert not bake.run(["sample_target", "vrf", "-t", "sample_test"])


def test_impl(bake, project):
    project("sample")
    assert not bake.run(["sample_target", "impl"])
    assert Path("work/sample_target/impl/output/sample.v").exists()


def test_impl_update_required(bake, capfd, project):
    """Second impl run is skipped when outputs are newer than sources."""
    project("sample")
    assert not bake.run(["sample_target", "impl"])
    assert not bake.run(["sample_target", "impl", "-v"])
    assert_in_stderr(capfd, "up-to-date")


def _elaborated_lib_names(block, recipe="impl"):
    from bake.step import Recipe
    r = Recipe(block, recipe)
    r.elaborate()
    return [lib.name for lib in r.data[0].libs]


def test_default_libs(bake, capfd, project):
    """A block without libs= gets config.bake.default_libs; one with libs=
    uses exactly those; the manifest can spell out defaults plus extras."""
    project("default_libs")
    assert not bake.run([])
    assert _elaborated_lib_names("plain") == ["cells"]
    assert _elaborated_lib_names("own") == ["other"]
    assert _elaborated_lib_names("more") == ["cells", "other"]
    assert not bake.run(["plain", "impl"])
    assert_not_in_stderr(capfd, "default libs")   # a silent fallback


def test_default_libs_option_appends_and_must_exist(bake, capfd, project):
    """-o bake.default_libs=name adds to the defaults for the run; an unknown
    name is a manifest error."""
    project("default_libs")
    assert not bake.run(["plain", "impl", "-o", "bake.default_libs=other"])
    assert _elaborated_lib_names("plain") == ["cells", "other"]
    assert bake.run(["plain", "impl", "-o", "bake.default_libs=nope"])
    assert_in_stderr(capfd, "default_libs names 'nope', which is not a registered library")


def test_impl_liberty_corners_consistent(bake, capfd, project):
    """A library lacking Liberty for a corner another library uses is
    rejected before anything runs; a corner nobody uses is not required."""
    project("lib_corners")
    assert not bake.run(["ok", "impl", "-n"])
    assert not bake.run(["partial", "impl", "-n"])
    assert bake.run(["broken", "impl", "-n"])
    assert_stderr(capfd, expect=["flow corners in use are TT, SS", "tt_only", ": SS"])


def test_impl_sdf_reaches_vrf(bake, project):
    """The SDF an impl step produces is handed to the following vrf step."""
    project("sample")
    assert not bake.run(["sample_target", "impl-vrf"])
    run_sh = vrf_run_sh(recipe="impl-vrf")
    assert "SDF=" in run_sh and "work/sample_target/impl/output/sample.sdf" in run_sh


def test_dummy_always_reruns(bake, capfd, project):
    """Dummy step (output_files=[]) always re-executes; never skipped."""
    project("sample")
    assert not bake.run(["sample_target", "dummy"])
    assert not bake.run(["sample_target", "dummy", "-v"])
    assert_not_in_stderr(capfd, "up-to-date")


@pytest.mark.parametrize("recipe, impl_dir", [
    ("dummy-vrf", None),
    ("impl-dummy", "impl"),
    ("dummy-impl", "dummy-impl"),        # impl's work dir is named after its recipe path
    ("dummy-impl-vrf", "dummy-impl"),
    ("impl-dummy-vrf", "impl"),
])
def test_recipes_with_dummy(bake, project, recipe, impl_dir):
    """Recipes combining dummy with impl and vrf run through; impl's outputs land
    under its recipe path."""
    project("sample")
    assert not bake.run(["sample_target", recipe])
    if impl_dir:
        assert Path(f"work/sample_target/{impl_dir}/output/sample.v").exists()


# ===========================================================================
# Tests — builtin vrf flow: pass/fail criteria and seed (fake simulator)
# ===========================================================================

def _fake_icarus(monkeypatch, project_dir, output):
    monkeypatch.setenv("PATH", f"{project_dir / 'fake_bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SIM_OUTPUT", output)


def test_vrf_exit_code_only_passes_on_error_line(bake, capfd, project, monkeypatch):
    """Without criteria only the exit code counts: an ERROR line with exit 0
    is a pass (Icarus returns 0 after $error). The seed is always logged."""
    _fake_icarus(monkeypatch, project("criteria"), "ERROR: bad value")
    assert not bake.run(["dut", "vrf", "-t", "exit_code_only"])
    assert_stderr(capfd, expect=["Simulation seed: ", "Step vrf completed"])


def test_vrf_outputs_missing_fails(bake, capfd, project, monkeypatch):
    """A test that does not write a file it declares fails."""
    _fake_icarus(monkeypatch, project("criteria"), "ok")
    assert bake.run(["dut", "vrf", "-t", "declares_output"])
    assert_in_stderr(capfd, "activity.vcd")


def test_vrf_outputs_make_it_skippable(bake, capfd, project, monkeypatch):
    """A test with outputs is skipped while they are up to date; without any it
    always runs."""
    _fake_icarus(monkeypatch, project("criteria"), "ok")
    assert not bake.run(["dut", "vrf", "-t", "declares_a_out"])
    capfd.readouterr()
    assert not bake.run(["dut", "vrf", "-t", "declares_a_out"])
    assert_stderr(capfd, expect=["up-to-date"], expect_not=["Simulation seed: "])
    assert not bake.run(["dut", "vrf", "-t", "exit_code_only"])
    capfd.readouterr()
    assert not bake.run(["dut", "vrf", "-t", "exit_code_only"])
    assert_in_stderr(capfd, "Simulation seed: ")


def test_vrf_fail_regex(bake, capfd, project, monkeypatch):
    """A line matching vrf_fail_regex fails the test although the simulator
    exited 0; without such a line it passes."""
    _fake_icarus(monkeypatch, project("criteria"), "ERROR: bad value")
    assert bake.run(["dut", "vrf", "-t", "fail_regex"])
    assert_in_stderr(capfd, "match vrf_fail_regex")
    monkeypatch.setenv("FAKE_SIM_OUTPUT", "no errors here")
    assert not bake.run(["dut", "vrf", "-t", "fail_regex"])


def test_vrf_pass_regex(bake, capfd, project, monkeypatch):
    """With vrf_pass_regex, a log without a matching line fails the test."""
    _fake_icarus(monkeypatch, project("criteria"), "sim ran")
    assert bake.run(["dut", "vrf", "-t", "pass_regex"])
    assert_in_stderr(capfd, "no line matches vrf_pass_regex")
    monkeypatch.setenv("FAKE_SIM_OUTPUT", "TEST PASSED")
    assert not bake.run(["dut", "vrf", "-t", "pass_regex"])
    assert "TEST PASSED" in Path("work/dut/vrf/pass_regex/bake_sim.log").read_text()


def _vrf_run_script():
    """The built-in vrf flow's run script, loaded as a module."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    import bake as bake_pkg
    path = Path(bake_pkg.__file__).parent / "builtin" / "vrf" / "flow" / "run.py.tpl"
    spec = spec_from_loader("vrf_run", SourceFileLoader("vrf_run", str(path)))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("counts, retval", [
    ({"UVM_ERROR": 0, "UVM_FATAL": 0}, 0),
    ({"UVM_ERROR": 3, "UVM_FATAL": 0}, 2),
    ({"UVM_ERROR": 0, "UVM_FATAL": 1}, 2),
    ({"UVM_ERROR": 21008, "UVM_FATAL": 0}, 2),     # "%s :%5d" leaves no space
    ({"UVM_ERROR": 123456, "UVM_FATAL": 0}, 2),
])
def test_vrf_uvm_summary_counts(tmp_path, counts, retval):
    """The UVM report summary fails the test on any UVM_ERROR or UVM_FATAL,
    however many digits the count has; a message quoting a severity before
    the summary does not count."""
    log = tmp_path / "sim.log"
    lines = ["UVM_ERROR : 7", "--- UVM Report Summary ---", "", "** Report counts by severity",
             "UVM_INFO :%5d" % 42, "UVM_WARNING :%5d" % 0]
    lines += ["%s :%5d" % (severity, count) for severity, count in counts.items()]
    log.write_text("\n".join(lines) + "\n")
    assert _vrf_run_script().check_uvm_summary(str(log)) == retval


def test_vrf_uvm_summary_missing(tmp_path):
    """A log without the UVM report summary fails: the test did not finish."""
    log = tmp_path / "sim.log"
    log.write_text("UVM_ERROR :    0\n")
    assert _vrf_run_script().check_uvm_summary(str(log)) == 2


def test_vrf_seed_from_config(bake, capfd, project, monkeypatch):
    """-o vrf.seed=N fixes the seed and it reaches the flow."""
    import json
    _fake_icarus(monkeypatch, project("criteria"), "ok")
    assert not bake.run(["dut", "vrf", "-t", "exit_code_only", "-o", "vrf.seed=42"])
    assert_in_stderr(capfd, "Simulation seed: 42")
    assert json.loads(Path("work/dut/vrf/exit_code_only/bake_vars.json").read_text())["BAKE_SIM_SEED"] == "42"


# ===========================================================================
# Tests — regression step (fake simulator)
# ===========================================================================

def _regression_project(project, monkeypatch, tmp_path):
    """The regression project with its fake simulator on PATH; returns the
    file the fake appends its command lines to."""
    calls = tmp_path / "sim_calls"
    monkeypatch.setenv("PATH", f"{project('regression') / 'fake_bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SIM_LOG", str(calls))
    return calls


def _simulations(calls):
    """The simulations the fake simulator ran: the seed bake gave each, then
    its arguments."""
    return [line.split()[1:] for line in calls.read_text().splitlines() if line.startswith("a.out ")]


def _regression_results(name):
    import csv
    with open(f"work/{name}/regression/results.csv", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def test_regression_runs_locally(bake, capfd, project, monkeypatch, tmp_path):
    """The built-in flow runs every run of a regression as a bake invocation
    in a directory of its own, with a random seed of its own; the runs keep
    the tests' shared build directory."""
    calls = _regression_project(project, monkeypatch, tmp_path)
    assert not bake.run(["smoke", "regression"])
    assert_in_stderr(capfd, "Regression smoke: 2 runs, 2 passed, 0 not")

    results = _regression_results("smoke")
    assert [(r["test"], r["run"], r["status"]) for r in results] == [("good", "1", "passed"), ("good", "2", "passed")]
    assert results[0]["seed"] and results[0]["seed"] != results[1]["seed"]
    for r in results:
        run_dir = Path(r["dir"])
        assert run_dir == Path.cwd() / "work/smoke/regression/runs/dut/good" / r["run"]
        assert f"Simulation seed: {r['seed']}" in (run_dir / "run.log").read_text()
        assert json.loads((run_dir / "bake_vars.json").read_text())["BAKE_SIM_BUILD_DIR"] == \
            str(Path.cwd() / "work/dut/vrf/_build")

    assert sorted(sim[0] for sim in _simulations(calls)) == sorted(r["seed"] for r in results)
    assert not Path("work/dut/vrf/good").exists()


def test_regression_failing_run(bake, capfd, project, monkeypatch, tmp_path):
    """A failing run fails the regression and is reported with the command
    that repeats it; a given seed is used as it is. Included regressions add
    their runs, which take the including one's options as well."""
    calls = _regression_project(project, monkeypatch, tmp_path)
    assert bake.run(["full", "regression"]) == 1
    out = stderr(capfd)
    assert "Regression full: 3 runs, 2 passed, 1 not" in out
    assert "repeat: bake dut vrf -t bad -o vrf.seed=7 -o vrf.runtime_options=+NIGHTLY" in out

    results = _regression_results("full")
    assert [(r["test"], r["seed"], r["status"]) for r in results][0] == ("bad", "7", "failed")
    assert [r["status"] for r in results[1:]] == ["passed", "passed"]
    sims = _simulations(calls)
    assert len(sims) == 3 and all("+NIGHTLY" in sim for sim in sims)


def test_regression_forwards_command_line_options(bake, project, monkeypatch, tmp_path):
    """-o options of the regression's command line reach every run."""
    calls = _regression_project(project, monkeypatch, tmp_path)
    assert not bake.run(["smoke", "regression", "-o", "vrf.runtime_options=+FROM_CLI"])
    sims = _simulations(calls)
    assert len(sims) == 2 and all("+FROM_CLI" in sim for sim in sims)


def test_regression_repeats_drawn_seed(bake, capfd, project, monkeypatch, tmp_path):
    """A failing run with a random seed is repeated with the seed bake drew
    for it, after its options."""
    _regression_project(project, monkeypatch, tmp_path)
    assert bake.run(["smoke", "regression", "-o", "vrf.runtime_options=+FAIL"]) == 1
    out = stderr(capfd)
    for r in _regression_results("smoke"):
        assert f"repeat: bake dut vrf -t good -o vrf.runtime_options=+FAIL -o vrf.seed={r['seed']}" in out


def test_regression_numbers_runs_across_includes(bake, project, monkeypatch, tmp_path):
    """A test listed again by an included regression adds runs, numbered on
    from the runs it has, each in a directory of its own."""
    _regression_project(project, monkeypatch, tmp_path)
    manifest = project("regression") / "manifest"
    manifest.write_text(manifest.read_text()
                        + 'regression(name="twice", target="dut", tests={"good": 1}, includes=["smoke"])\n')
    assert not bake.run(["twice", "regression"])
    results = _regression_results("twice")
    assert [(r["test"], r["run"], r["status"]) for r in results] == \
        [("good", "1", "passed"), ("good", "2", "passed"), ("good", "3", "passed")]
    assert len({r["dir"] for r in results}) == 3


def test_regression_own_flow(bake, capfd, project, monkeypatch, tmp_path):
    """A project's own regression flow only has to start each run's command
    in a directory of its own, which becomes the test's work directory, and
    to fail when a run fails."""
    _regression_project(project, monkeypatch, tmp_path)
    monkeypatch.setenv("BAKE_TEST_OWN_FLOW", "1")
    assert not bake.run(["smoke", "regression"])
    assert_stderr(capfd, expect=["dut/good/1: passed", "dut/good/2: passed"])
    for n in (1, 2):
        run_dir = Path(f"work/smoke/regression/runs/dut/good/{n}")
        assert json.loads((run_dir / "bake_vars.json").read_text())["BAKE_SIM_BUILD_DIR"] == \
            str(Path.cwd() / "work/dut/vrf/_build")

    assert bake.run(["full", "regression"]) == 1
    assert_stderr(capfd, expect=["dut/bad/1: failed", "dut/good/2: passed"])


def test_regression_interrupted(project, monkeypatch, tmp_path):
    """An interrupted regression starts no further run, and the running one
    stops with it; nothing is left running."""
    calls = _regression_project(project, monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_SIM_SECONDS", "987")
    manifest = Path("manifest")
    manifest.write_text(manifest.read_text() + 'config.regression.flow_options = {"jobs": 1}\n')
    with open(tmp_path / "bake.log", "w+") as log:
        bake_proc = subprocess.Popen([sys.executable, "-c", "from bake.cli import main; main()",
                                      "full", "regression", "-o", "bake.kill_grace=5"],
                                     stdout=log, stderr=subprocess.STDOUT)
        _wait_for(lambda: calls.exists() and _simulations(calls))
        bake_proc.send_signal(signal.SIGINT)
        assert bake_proc.wait(timeout=60) == 1
    out = (tmp_path / "bake.log").read_text()
    assert "Regression full interrupted: no further run starts" in out
    assert "interrupted by SIGINT" in out
    assert [r["status"] for r in _regression_results("full")] == ["stopped", "not run", "not run"]
    assert len(_simulations(calls)) == 1
    assert not [p for p in Path("/proc").iterdir() if p.name.isdigit() and _cmdline(p) == "sleep 987"]


def _cmdline(proc_dir):
    try:
        return (proc_dir / "cmdline").read_bytes().replace(b"\0", b" ").decode().strip()
    except OSError:
        return ""


@pytest.mark.parametrize("declaration, message", [
    ('regression(name="r", tests=["good"])', "tests= needs target="),
    ('regression(name="r", target="dut", tests={"good": 0})', "runs 0 times"),
    ('regression(name="r", target="dut", tests={"good": []})', "empty list of seeds"),
    ('regression(name="r", target="dut", tests="good", options="+X")', "is not of the form [section.]attribute=value"),
    ('regression(name="r", includes=["dut"])', "cannot include 'dut', which is rtl"),
    ('regression(name="r", target="dut", tests=["nope"])', "block 'dut' has no test 'nope'"),
    ('regression(name="r", target="nodut", tests=["good"])', "target 'nodut' is not a block"),
    ('regression(name="r", target="dut", tests=["good"], recipe="impl")', "must end with vrf"),
    ('regression(name="r")', "has no runs"),
])
def test_regression_declaration_errors(bake, capfd, project, declaration, message):
    """What a regression() must declare, checked when its manifest loads or
    when it runs (tests and blocks may be declared after it)."""
    manifest = project("regression") / "manifest"
    manifest.write_text(manifest.read_text() + declaration + "\n")
    assert bake.run(["r", "regression"])
    assert_in_stderr(capfd, message)

# ===========================================================================
# Tests — sweep step
# ===========================================================================

def test_sweep_runs_variants_and_reports(bake, capfd, project):
    """Every variant runs the recipe in runs/<variant>/ with the sweep's
    options then its own; report.md tabulates the runs' summary.json and
    says how to inspect each; a failing variant fails the sweep."""
    project("sweep")
    assert bake.run(["widths", "sweep"]) == 1
    sweep_dir = Path("work/widths/sweep")
    assert Path(sweep_dir / "runs/w8/dut/impl/output/dut.v").is_file()
    report = (sweep_dir / "report.md").read_text()
    for expected in ("# Sweep widths", "Which data width fits?", "- **Runs:** `dut impl`, 3 variants, 3 finished",
                     "- **Options of every variant:** `fail=false`",
                     "| Variant | Options | Status | Stage | Area | Density |",
                     "| w8 | `width=8` | passed | route | 80 um2 | 8.5% |",
                     "| w32 | `width=32`, `fail=true` | failed | route | 320 um2 | 32.5% |",
                     "### w16", "- width 16", "## Conclusion", "## Inspect",
                     "- **w16**: work directory `runs/w16/dut/impl`, log `runs/w16/run.log`",
                     "  - rerun: `bake -m $P dut impl -o fail=false -o width=16 -o bake.output_dir=runs/w16`",
                     "  - netlist: `cd runs/w16/dut/impl && cat output/dut.v`, then `read it`"):
        assert expected in report, expected
    rows = list(csv.reader(open(sweep_dir / "results.csv", encoding="utf-8")))
    assert rows[0][:5] == ["variant", "status", "stage", "seconds", "area"]
    assert [r[1] for r in rows[1:]] == ["passed", "passed", "failed"]
    assert_stderr(capfd, expect=["3 variants, 2 passed, 0 partial, 1 not", "failed w32"])
    assert not Path(sweep_dir / "sweep.pid").exists()


def test_sweep_reports_running_variants(bake, project):
    """The report is rewritten as each variant starts, so it shows the
    variants running."""
    project("sweep")
    bake.run(["widths", "sweep"])
    seen = Path("work/widths/sweep/runs/w8/dut/impl/report_seen.md").read_text()
    assert "| w8 | `width=8` | running |" in seen
    # Run again with another input: the earlier summary is not the running one's
    bake.run(["widths", "sweep", "-o", "sleep=1"])
    seen = Path("work/widths/sweep/runs/w8/dut/impl/report_seen.md").read_text()
    assert "| w8 | `width=8` | running | — |" in seen.splitlines()


def test_sweep_reruns_only_changed_variants(bake, project):
    """The run directories are kept: a variant whose inputs did not change is
    up to date when the sweep runs again."""
    project("sweep")
    bake.run(["widths", "sweep"])
    bake.run(["widths", "sweep"])
    assert "up-to-date" in Path("work/widths/sweep/runs/w8/run.log").read_text()


def test_sweep_command_line_options_win(bake, project):
    """The sweep's command line's -o options come after the variants' own."""
    project("sweep")
    assert not bake.run(["widths", "sweep", "-o", "fail=false"])
    assert "| w32 | `width=32`, `fail=true` | passed |" in Path("work/widths/sweep/report.md").read_text()


def test_sweep_without_summary(bake, project):
    """A run whose flow writes no summary.json still has its status, and a
    failing one points at its log."""
    manifest = project("sweep") / "manifest"
    manifest.write_text(manifest.read_text().replace('config.impl.flow = "summary_impl"',
                                                     'config.impl.flow = "dummy_impl"'))
    assert not bake.run(["widths", "sweep"])
    report = Path("work/widths/sweep/report.md").read_text()
    lines = report.splitlines()
    assert "| Variant | Options | Status | Stage |" in lines and "|---|---|---|---|" in lines
    assert "| w8 | `width=8` | passed | — |" in lines


def test_sweep_partial_variant(bake, capfd, project):
    """A variant whose flow finishes without every output the step expects
    is partial: reported, but the sweep passes."""
    manifest = project("sweep") / "manifest"
    manifest.write_text(manifest.read_text() + 'sweep(name="part", target="dut", recipe="impl", '
                        'variants={"none": ["impl.flow=plain_run"]})\n')
    assert not bake.run(["part", "sweep"])
    report = Path("work/part/sweep/report.md").read_text()
    assert "| none | `impl.flow=plain_run` | partial |" in report
    assert "Partial: the flow finished, but the step lacks outputs it expects" in report
    assert_in_stderr(capfd, "1 variants, 0 passed, 1 partial, 0 not")


def test_sweep_timeout_stops_a_variant(bake, project):
    """A variant running past the flow's timeout is stopped and reported."""
    manifest = project("sweep") / "manifest"
    manifest.write_text(manifest.read_text() + 'config.sweep.flow_options = {"timeout": 1}\n'
                        'sweep(name="slow", target="dut", recipe="impl", '
                        'variants={"quick": [], "sleepy": ["sleep=20"]})\n')
    start = time.monotonic()
    assert bake.run(["slow", "sweep"]) == 1
    assert time.monotonic() - start < 15
    report = Path("work/slow/sweep/report.md").read_text()
    assert "| quick | — | passed |" in report and "| sleepy | `sleep=20` | timeout |" in report
    assert "Timeout without a summary: see `" in report


def test_sweep_of_a_vrf_recipe(bake, project, monkeypatch, tmp_path):
    """A sweep runs a vrf recipe too (the test chosen with bake.test); the
    built-in vrf flow's summary.json, in the test's directory, gives the
    seed and how to read the simulator's output."""
    _regression_project(project, monkeypatch, tmp_path)
    manifest = Path("manifest")
    manifest.write_text(manifest.read_text() + 'from bake import sweep\n'
                        'sweep(name="seeds", target="dut", recipe="vrf", options=["bake.test=good"], '
                        'variants={"s1": ["vrf.seed=1"], "s2": ["vrf.seed=2"]})\n')
    assert not bake.run(["seeds", "sweep"])
    assert json.loads(Path("work/seeds/sweep/runs/s1/dut/vrf/good/summary.json").read_text())["status"] == "passed"
    report = Path("work/seeds/sweep/report.md").read_text()
    assert "| Variant | Options | Status | Stage | Seed |" in report
    assert "| s2 | `vrf.seed=2` | passed | simulation | 2 |" in report
    assert "  - simulator output: `cd runs/s1/dut/vrf/good && less bake_sim.log`" in report


@pytest.mark.parametrize("declaration, message", [
    ('sweep(name="s", recipe="impl", variants={"a": []})', "target= names the block"),
    ('sweep(name="s", target="dut", variants={"a": []})', "recipe= names what each variant runs"),
    ('sweep(name="s", target="dut", recipe="impl")', "variants= is empty"),
    ('sweep(name="s", target="dut", recipe="impl", variants=["a"])', "variants= takes a dict"),
    ('sweep(name="s", target="dut", recipe="impl", variants={"a b": []})', "variant 'a b' needs a name"),
    ('sweep(name="s", target="dut", recipe="impl", variants={"a": ["+X"]})',
     "variant 'a': '+X' is not of the form [section.]attribute=value"),
    ('sweep(name="s", target="dut", recipe="impl", options="x", variants={"a": []})',
     "options=: 'x' is not of the form"),
    ('sweep(name="s", target="dut", recipe="impl", includes=["dut"], variants={"a": []})', "a sweep includes nothing"),
    ('sweep(name="s", target="nodut", recipe="impl", variants={"a": []})', "target 'nodut' is not a block"),
    ('sweep(name="s", target="dut", recipe="fuzz", variants={"a": []})', "names unknown step 'fuzz'"),
    ('sweep(name="s", target="widths", recipe="impl", variants={"a": []})', "target 'widths' is a sweep()"),
])
def test_sweep_declaration_errors(bake, capfd, project, declaration, message):
    """What a sweep() must declare, checked when its manifest loads or when
    it runs."""
    manifest = project("sweep") / "manifest"
    manifest.write_text(manifest.read_text() + declaration + "\n")
    assert bake.run(["s", "sweep"])
    assert_in_stderr(capfd, message)


def test_regression_takes_project_options(bake, project):
    """regression(options=) takes an option of the project, as -o does."""
    manifest = project("regression") / "manifest"
    manifest.write_text(manifest.read_text().replace(
        "from bake import block, flow, regression, test\n",
        "from bake import block, flow, project, regression, test\n\nproject(\"r\", width=8)\n")
        + 'regression(name="wide", target="dut", tests="good", options="width=16")\n')
    assert bake.run([]) == 0


# ===========================================================================
# Tests — the processes of a step (interrupts, leftovers)
# ===========================================================================

def _running(pid):
    """Whether a process exists and has not exited (a zombie has)."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return text[text.rindex(")") + 2] != "Z"


def _wait_for(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _leak_pids(tmp_path):
    return [int(p) for p in (tmp_path / "pids").read_text().split()]


def _leaky_project(project, monkeypatch, tmp_path, mode):
    """The leaky project, whose flow writes the pids of the processes it
    leaves to tmp_path/pids."""
    project("leaky")
    monkeypatch.setenv("LEAK_PIDS", str(tmp_path / "pids"))
    monkeypatch.setenv("LEAK_MODE", mode)


def _spawn_bake(args, log):
    """bake as a process of its own, so that it can be sent signals."""
    return subprocess.Popen([sys.executable, "-c", "from bake.cli import main; main()", *args],
                            stdout=log, stderr=subprocess.STDOUT)


def test_step_leftovers_are_ended(bake, capfd, project, monkeypatch, tmp_path):
    """A step owns the processes its flow starts: those still running when
    its script exits are ended and named, whether they stayed in the
    script's process group, left its session or were orphaned. How bake
    tracks them is not said when bake chose it."""
    _leaky_project(project, monkeypatch, tmp_path, "exit")
    assert not bake.run(["t", "leak", "-o", "bake.kill_grace=5"])
    out = stderr(capfd)
    assert "process tracking" not in out
    assert "The flow left 3 processes running" in out
    for pid in _leak_pids(tmp_path):
        assert f"{pid}  sleep 1000" in out
        assert not _running(pid)


def test_group_tracking_misses_escaped_processes(bake, capfd, project, monkeypatch, tmp_path):
    """process_tracking=group is bake's behaviour before trackers: what a
    flow leaves keeps running."""
    _leaky_project(project, monkeypatch, tmp_path, "exit")
    assert not bake.run(["t", "leak", "-o", "bake.process_tracking=group"])
    pids = _leak_pids(tmp_path)
    try:
        assert_not_in_stderr(capfd, "The flow left")
        assert all(_running(pid) for pid in pids)
    finally:
        for pid in pids:
            os.kill(pid, signal.SIGKILL)


@pytest.mark.parametrize("mode, signum", [
    ("wait", signal.SIGINT),
    ("wait", signal.SIGTERM),
    ("wait", signal.SIGHUP),      # the terminal closed
    ("trap", signal.SIGINT),      # the flow's script returns 0 when interrupted
])
def test_interrupt_reaches_every_flow_process(project, monkeypatch, tmp_path, mode, signum):
    """An interrupt of bake is passed on to every process of the running
    step, and the step fails, whatever its script returns."""
    _leaky_project(project, monkeypatch, tmp_path, mode)
    with open(tmp_path / "bake.log", "w+") as log:
        bake_proc = _spawn_bake(["t", "leak", "-o", "bake.kill_grace=5"], log)
        _wait_for(lambda: (tmp_path / "pids.ready").exists())
        bake_proc.send_signal(signum)
        assert bake_proc.wait(timeout=60) == 1
    out = (tmp_path / "bake.log").read_text()
    name = signal.Signals(signum).name
    assert f"Received {name}, forwarding it to" in out
    assert f"interrupted by {name}" in out
    for pid in _leak_pids(tmp_path):
        assert not _running(pid)


def test_second_interrupt_kills_the_flow(project, monkeypatch, tmp_path):
    """A flow that ignores the interrupt is killed at the second."""
    _leaky_project(project, monkeypatch, tmp_path, "stubborn")
    with open(tmp_path / "bake.log", "w+") as log:
        bake_proc = _spawn_bake(["t", "leak"], log)
        _wait_for(lambda: (tmp_path / "pids.ready").exists())
        bake_proc.send_signal(signal.SIGINT)
        _wait_for(lambda: "forwarding it to" in (tmp_path / "bake.log").read_text())
        time.sleep(0.5)
        assert bake_proc.poll() is None
        bake_proc.send_signal(signal.SIGINT)
        assert bake_proc.wait(timeout=30) == 1
    assert "Received SIGINT again, killing" in (tmp_path / "bake.log").read_text()
    for pid in _leak_pids(tmp_path):
        assert not _running(pid)


def test_process_tracking_values(bake, capfd, project, monkeypatch, tmp_path):
    """An unknown mechanism is an error (one of -o's choices). Where bake
    cannot make the cgroups asked for, it says so, with why, before running
    anything, and falls back to the subreaper; it does not look when no flow
    is to run."""
    from bake import procs
    _leaky_project(project, monkeypatch, tmp_path, "exit")
    assert bake.run(["t", "leak", "-o", "bake.process_tracking=jail"]) == 1
    assert_in_stderr(capfd, "takes one of auto, cgroup, subreaper, group, not 'jail'")

    monkeypatch.setattr(procs, "_own_cgroup_parent", lambda: (None, "no cgroup here"))
    monkeypatch.setattr(procs, "_systemd_user", lambda: (False, "no systemd either"))
    cgroup = ["t", "leak", "-o", "bake.process_tracking=cgroup", "-o", "bake.kill_grace=5"]
    fallback = "cgroups unavailable (no cgroup here; no systemd either); falling back to subreaper process tracking."
    assert not bake.run(cgroup)
    out = stderr(capfd)
    assert out.index(fallback) < out.index("Running leak on block t")
    assert "The flow left 3 processes running (subreaper)" in out

    for no_flow in (["-n"], ["-c"], ["-p"]):
        assert not bake.run(cgroup + no_flow)
        assert_not_in_stderr(capfd, "cgroups unavailable")


def test_own_cgroup_detection(monkeypatch, tmp_path):
    """bake makes its cgroups below its own, when the cgroup2 file system is
    writable and so is that cgroup."""
    from bake import procs
    (tmp_path / "user" / "me").mkdir(parents=True)
    (tmp_path / "user" / "me" / "cgroup.procs").touch()
    monkeypatch.setattr(procs, "own_cgroup", lambda pid="self": "/user/me")

    monkeypatch.setattr(procs, "_cgroup_mount", lambda root: None)
    assert procs._own_cgroup_parent(tmp_path) == (None, f"no cgroup v2 file system at {tmp_path}")
    monkeypatch.setattr(procs, "_cgroup_mount", lambda root: ["ro", "nosuid"])
    assert procs._own_cgroup_parent(tmp_path) == (None, f"{tmp_path} is mounted read-only")
    monkeypatch.setattr(procs, "_cgroup_mount", lambda root: ["rw", "nosuid"])
    assert procs._own_cgroup_parent(tmp_path) == (tmp_path / "user" / "me", None)


def _sleepers(n):
    return [subprocess.Popen(["sleep", "1000"]) for _ in range(n)]


def test_cgroup_tracker(capfd, tmp_path):
    """In a cgroup, a step's processes are those of the cgroup and of the
    cgroups below it; those left are ended and named."""
    from bake import procs
    tracker = procs.CgroupTracker(parent=tmp_path)
    sub = tracker.path / "sub"
    sub.mkdir()
    sleepers = _sleepers(3)
    (tracker.path / "cgroup.procs").write_text(f"{sleepers[0].pid}\n{sleepers[1].pid}\n")
    (sub / "cgroup.procs").write_text(f"{sleepers[2].pid}\n")
    try:
        assert tracker.path.name.startswith(f"bake.{os.getpid()}.")
        assert tracker.pids() == {s.pid for s in sleepers}
        tracker.end(5)
        assert not tracker.pids()
        out = stderr(capfd)
        assert f"The flow left 3 processes running (cgroup {tracker.path})" in out
        assert f"{sleepers[2].pid}  sleep 1000" in out
    finally:
        for s in sleepers:
            s.kill()
            s.wait()


def test_cgroup_left_by_a_killed_bake(capfd, tmp_path):
    """The processes in the cgroup of a bake that is gone are killed, and
    its cgroup removed, by the next bake; those of a running bake are not."""
    from bake import procs
    gone = subprocess.Popen(["true"])
    gone.wait()
    stale, live = tmp_path / f"bake.{gone.pid}.4", tmp_path / f"bake.{os.getppid()}.1"
    stale.mkdir()
    live.mkdir()
    sleepers = _sleepers(2)
    (stale / "cgroup.procs").write_text(f"{sleepers[0].pid}\n")
    (live / "cgroup.procs").write_text(f"{sleepers[1].pid}\n")
    try:
        procs.CgroupTracker(parent=tmp_path)
        assert sleepers[0].wait(timeout=5) == -signal.SIGKILL
        assert sleepers[1].poll() is None
        assert_in_stderr(capfd, f"Killing 1 processes left by an earlier bake (pid {gone.pid}) in {stale}")
    finally:
        for s in sleepers:
            s.kill()
            s.wait()


def _cgroups_here():
    from bake import procs
    return procs._own_cgroup_parent()[0] is not None or procs._systemd_user()[0]


@pytest.mark.skipif(not sys.platform.startswith("linux") or not _cgroups_here(),
                    reason="bake cannot make cgroups here")
def test_step_in_a_real_cgroup(bake, capfd, project, monkeypatch, tmp_path):
    """Where bake can make cgroups, a step runs in one, and what its flow
    leaves is ended."""
    _leaky_project(project, monkeypatch, tmp_path, "exit")
    assert not bake.run(["t", "leak", "-o", "bake.process_tracking=cgroup", "-o", "bake.kill_grace=5"])
    assert_stderr(capfd, expect=["The flow left 3 processes running (cgroup"], expect_not=["cgroups unavailable"])
    for pid in _leak_pids(tmp_path):
        assert not _running(pid)


# ===========================================================================
# Tests — TMR step (tmrg required)
# ===========================================================================

@tmrg_required
@pytest.mark.parametrize("recipe, outputs", [
    ("tmr", ["tmr"]),
    ("tmr-vrf", ["tmr"]),
    ("tmr-impl", ["tmr", "tmr-impl"]),
    ("tmr-impl-vrf", ["tmr", "tmr-impl"]),
    ("tmr-dummy", ["tmr"]),
    ("tmr-dummy-impl", ["tmr", "tmr-dummy-impl"]),
])
def test_tmr_recipes(bake, project, recipe, outputs):
    """Recipes starting with tmr produce the triplicated netlist at every step."""
    project("sample")
    assert not bake.run(["sample_target", recipe])
    for step_dir in outputs:
        assert Path(f"work/sample_target/{step_dir}/output/sampleTMR.v").exists()


def test_tmr_refuses_same_basename(bake, capfd, project):
    """Two RTL files with the same name would collide in tmr's output."""
    project("tmr_clash")
    assert bake.run(["sample_target", "tmr", "-n"])
    assert_stderr(capfd, expect=["would overwrite each other", "sample.v:", "Rename one of them"])


@tmrg_required
def test_tmr_impl_update_required(bake, project):
    """tmr-impl is skipped on re-run when outputs are up-to-date."""
    project("sample")
    assert not bake.run(["sample_target", "tmr-impl", "-v"])
    assert not bake.run(["sample_target", "tmr-impl"])
    assert Path("work/sample_target/tmr-impl/output/sampleTMR.v").exists()


@tmrg_required
def test_tmr_clean(bake, project):
    """-c removes only the tmr work directory."""
    project("sample")
    assert not bake.run(["sample_target", "tmr"])
    assert not bake.run(["sample_target", "tmr", "-c"])
    assert not Path("work/sample_target/tmr/output/sampleTMR.v").exists()


@tmrg_required
def test_tmr_impl_clean(bake, project):
    """-c on tmr-impl removes only the tmr-impl work directory, leaving tmr intact."""
    project("sample")
    assert not bake.run(["sample_target", "tmr-impl"])
    assert not bake.run(["sample_target", "tmr-impl", "-c"])
    assert Path("work/sample_target/tmr/output/sampleTMR.v").exists()
    assert not Path("work/sample_target/tmr-impl/output/sampleTMR.v").exists()


# ===========================================================================
# Tests — hierarchical designs (includes and dependencies)
# ===========================================================================

def test_include_forms_parse(bake, capfd, project):
    """List and dict includes parse; a block with a recipe-form include is
    listed with the state of its dependency."""
    project("hier")
    assert not bake.run([])
    assert_stderr(capfd, expect=[
        "- top_dict",
        "- top2  (needs block impl: not built)",
        "- top3  (needs block tmr-impl: not built)",
    ])


def test_include_string_rejected(bake, capfd, project):
    project("hier_string")
    assert bake.run([])
    assert_in_stderr(capfd, "Block includes must be a list or a dict.")


def test_include_unknown_step_rejected(bake, capfd, project):
    """An invalid step name in an include recipe fails once all manifests are loaded."""
    project("hier_bad_step")
    assert bake.run([])
    assert_stderr(capfd, expect=("unknown step", "invalid"))


def test_include_unknown_block_rejected(bake, capfd, project):
    project("hier_unknown_block")
    assert bake.run([])
    assert_stderr(capfd, expect=("includes unknown block", "ghost"))


def test_include_forward_reference(bake, capfd, project):
    """A block may include one that is defined later in the manifest."""
    project("hier_forward")
    assert not bake.run([])
    assert_in_stderr(capfd, "needs block impl: not built")


def test_include_cycle_rejected(bake, capfd, project):
    project("hier_cycle")
    assert bake.run([])
    assert_in_stderr(capfd, "include cycle")


def test_skip_on_include_errors_rejected(bake, capfd, project):
    """The removed flag is reported with the migration message, not silently ignored."""
    project("removed_flag")
    assert bake.run([])
    assert_in_stderr(capfd, "skip_on_include_errors has been removed")


def test_include_builds_dependency(bake, capfd, project):
    """Running vrf on top2 builds `block impl` first and simulates with its netlist."""
    project("hier")
    assert not bake.run(["top2", "vrf"])
    assert "Running impl on block block (dependency of top2)" in stderr(capfd)
    assert Path("work/block/impl/output/block.v").is_file()
    design = next(ln for ln in vrf_run_sh("top2", "top2_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert "work/block/impl/output/block.v" in design    # the netlist stands in ...
    assert "rtl/block.v" not in design                   # ... for the RTL
    assert "rtl/top.v" in design
    assert not bake.run([])
    assert_in_stderr(capfd, "top2  (needs block impl: up to date)")


def test_include_dependency_up_to_date_skipped(bake, capfd, project):
    project("hier")
    assert not bake.run(["top2", "vrf"])
    assert not bake.run(["top2", "vrf"])
    assert_in_stderr(capfd, "Output files are up-to-date, skipping step impl")


def test_include_stale_dependency_rebuilt(bake, capfd, project):
    """A dependency whose sources changed is rebuilt before the block runs."""
    project("hier")
    assert not bake.run(["top2", "vrf"])
    time.sleep(0.05)
    Path("../rtl/block.v").touch()
    assert not bake.run([])
    assert_in_stderr(capfd, "top2  (needs block impl: stale (source files changed))")
    assert not bake.run(["top2", "vrf"])
    assert_stderr(capfd, expect=["Source files are newer", "Step impl completed"])


def test_force_does_not_force_dependency(bake, capfd, project):
    """-f re-runs the requested recipe only; an up-to-date dependency is skipped."""
    project("hier")
    assert not bake.run(["top2", "vrf"])
    assert not bake.run(["top2", "vrf", "-f"])
    assert_stderr(capfd, expect=["Output files are up-to-date, skipping step impl", "Force flag set"])


def test_clean_leaves_dependency(bake, project):
    """-c removes the requested block's work directory, not the dependency's."""
    project("hier")
    assert not bake.run(["top2", "vrf"])
    assert not bake.run(["top2", "vrf", "-c"])
    assert not Path("work/top2/vrf/top2_test").exists()
    assert Path("work/block/impl/output/block.v").is_file()


def test_populate_only_last_step(bake, project):
    """-p populates the flow of the recipe's last step only: not its
    dependencies', and runs nothing."""
    project("hier")
    assert not bake.run(["top2", "vrf", "-p"])
    assert Path("flow/top2/vrf/top2_test").is_dir()
    assert not Path("flow/block").exists()
    assert not Path("work").exists()


@pytest.mark.parametrize("recipe, message", [
    ("impl-tmr", "Step tmr cannot run on block 'sample_target' after impl: tmr takes rtl, "
                 "and the block after impl is lib."),
    ("impl-impl", "Step impl cannot run on block 'sample_target' after impl"),
])
def test_step_refuses_kind(bake, capfd, project, recipe, message):
    """A step refuses data of a kind it does not take, before anything runs."""
    project("sample")
    assert bake.run(["sample_target", recipe, "-n"])
    assert_stderr(capfd, expect=[message], expect_not=["Traceback"])


def test_macro_is_included_as_a_macro(bake, capfd, project):
    """A macro() included into RTL is a macro: impl gets its abstracts, vrf
    its netlist; on its own it is simulated as a netlist and refused by tmr."""
    project("macro")
    assert not bake.run(["-l"])
    assert_stderr(capfd, expect=["Available macros:\\n[bake] INFO\\t - macro"])
    assert not bake.run([])
    assert_stderr(capfd, expect=["- macro  (lib)", "- impl  (rtl -> lib)", "- tmr  (rtl)", "- vrf  (rtl or lib)"])
    assert not bake.run(["top", "impl"])
    tpl = json.loads(Path("work/top/impl/bake_vars.json").read_text())
    assert tpl["BAKE_MACRO_PHYSICAL"][0].endswith("rtl/block.v")
    assert tpl["BAKE_MACRO_LIBERTY_FILES_TC"][0].endswith("rtl/block.v")
    assert [Path(f).name for f in tpl["BAKE_MACRO_STREAM_FILES"]] == ["block.v"]
    assert [Path(f).name for f in tpl["BAKE_MACRO_LVS_FILES"]] == ["top.v"]
    assert Path(tpl["BAKE_MACRO_LVS_FILES"][0]).is_absolute()
    assert tpl["BAKE_DESIGN_VERILOG_FILES"][0].endswith("rtl/top.v")
    assert not bake.run(["top", "vrf"])
    design = next(ln for ln in vrf_run_sh("top", "top_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert "rtl/block.v" in design and "rtl/top.v" in design
    assert not bake.run(["macro", "vrf"])
    assert bake.run(["macro", "tmr", "-n"])
    assert_in_stderr(capfd, "tmr takes rtl, and the block is lib.")


def test_blackbox_writes_the_views_a_macro_lacks(bake, capfd, project):
    """A macro() with a LEF only: blackbox writes its port-only Verilog and
    black-box Liberty, which a block including it after blackbox gets as
    the macro's netlist and its Liberty for the configured corners."""
    project("blackbox")
    assert not bake.run(["top", "impl"])
    assert_stderr(capfd, expect=["no timing, and will not be timed: busy"])
    out = Path("work/adc/blackbox/output")
    assert "output [2:0] dout;" in (out / "adc.v").read_text()
    assert "VDD" not in (out / "adc.v").read_text()
    liberty = (out / "adc.lib").read_text()
    assert "area : 1020 ;" in liberty and "timing_type : setup_rising ;" in liberty
    tpl = json.loads(Path("work/top/impl/bake_vars.json").read_text())
    assert tpl["BAKE_MACRO_NETLIST_FILES"] == [str((out / "adc.v").resolve())]
    assert tpl["BAKE_MACRO_LIBERTY_FILES_TC"] == [str((out / "adc.lib").resolve())]
    assert tpl["BAKE_MACRO_PHYSICAL"][0].endswith("blackbox/adc.lef")
    # Up to date until the LEF changes
    assert not bake.run(["adc", "blackbox"])
    assert_in_stderr(capfd, "Output files are up-to-date, skipping step blackbox.")
    Path("adc.lef").write_text(Path("adc.lef").read_text().replace("SIZE 40 BY", "SIZE 50 BY"))
    assert not bake.run(["adc", "blackbox"])
    assert "area : 1275 ;" in (out / "adc.lib").read_text()


def test_blackbox_refuses_a_macro_without_lef_or_with_its_views(bake, capfd, project):
    project("macro")
    assert bake.run(["macro", "blackbox", "-n"])
    assert_in_stderr(capfd, "Step blackbox for block 'macro': the block has no LEF file (layout_info=).")
    project("blackbox_no_corners")
    assert bake.run(["adc", "blackbox", "-n"])
    assert_in_stderr(capfd, "config.blackbox.corners is empty")


def test_portscheck_compares_a_blocks_views(bake, capfd, project):
    """portscheck reads the top cell from each view of lib data and fails on
    what they disagree on, waivers aside; after blackbox the views agree."""
    project("portscheck")
    assert not bake.run(["adc", "blackbox-portscheck"])
    assert_in_stderr(capfd, "The 3 views of adc agree on its ports")
    assert bake.run(["adc_bad", "portscheck"])
    assert_stderr(capfd, expect=["start: direction differs: input in lef, lvs; output in netlist",
                                 "busy: missing from netlist; in lef, lvs",
                                 "(waived: the LVS netlist takes VSS from the substrate)",
                                 "2 finding(s) on the ports of adc"])
    report = json.loads(Path("work/adc_bad/portscheck/output/portscheck.json").read_text())
    assert [v["name"] for v in report["views"]] == ["lef", "netlist", "lvs"]
    assert {f["port"]: bool(f["waived"]) for f in report["findings"]} == {
        "start": False, "busy": False, "VSS": True}
    # A block with one view has nothing to compare
    assert bake.run(["adc", "portscheck", "-n"])
    assert_in_stderr(capfd, "fewer than two views of the top cell to compare (it has: lef)")


def _fake_verilator(monkeypatch, project_dir, output="", code=0):
    monkeypatch.setenv("PATH", f"{project_dir / 'fake_bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_LINT_OUTPUT", output)
    monkeypatch.setenv("FAKE_LINT_EXIT", str(code))


def test_lint_hands_the_flow_the_block_and_its_files(bake, capfd, project, monkeypatch):
    """lint gives its flow the block's sources, defines, parameters and the
    rule, setup and waiver files for the block ("*" first); the built-in
    flow passes the .vlt files to Verilator and lists the others as not
    read, and hands the RTL on."""
    _fake_verilator(monkeypatch, project("lint"))
    assert not bake.run(["counter", "lint"])
    out = Path("work/counter/lint/output")
    args = (out / "verilator.args").read_text().splitlines()
    assert args[:4] == ["--lint-only", "-Wno-fatal", "--top-module", "counter"]
    # The .vlt files go ahead of the sources: older Verilators apply one only to
    # the files read after it
    vlts = [a for a in args if a.endswith(".vlt") and not a.endswith("/waivers.vlt")]
    assert [Path(a).name for a in vlts] == ["counter.vlt", "bbox.vlt"]
    assert args.index(vlts[-1]) < args.index("-f")
    assert not any(a.endswith(".tcl") for a in args)
    files = (out / "files.f").read_text().splitlines()
    assert files[0] == "+define+LINT"
    assert [Path(f).name for f in files[1:]] == ["vendor_model.sv", "counter.sv"]
    assert 'lint_off -file "' in (out / "bbox.vlt").read_text()
    assert "counter_setup.tcl" in (out / "lint.md").read_text()
    summary = json.loads(Path("work/counter/lint/summary.json").read_text())
    assert summary["status"] == "passed"
    assert summary["notes"][0].startswith("not read: ") and summary["notes"][0].endswith("counter_setup.tcl")
    variables = json.loads(Path("work/counter/lint/bake_vars.json").read_text())
    assert [Path(f).name for f in variables["BAKE_LINT_SETUP"]] == ["counter_setup.tcl"]
    assert [Path(f).name for f in variables["BAKE_LINT_WAIVERS"]] == ["counter.vlt"]
    assert variables["BAKE_LINT_BBOX"] == ["vendor_model"]

    # A block of its own: its parameters, none of counter's waivers
    assert not bake.run(["counter_wide", "lint"])
    args = Path("work/counter_wide/lint/output/verilator.args").read_text().splitlines()
    assert "-GWIDTH=8" in args
    assert not any(a.endswith("counter.vlt") for a in args)


def test_lint_fails_on_an_error_and_with_strict_on_a_warning(bake, capfd, project, monkeypatch):
    """The built-in flow fails on Verilator's errors, on a run that exits
    nonzero without one, and with lint.strict on a warning too."""
    path = project("lint")
    warning = "%Warning-WIDTHTRUNC: /x/counter.sv:18:5: Operator ASSIGNDLY expects 4 bits\\n" \
              "    : ... note: In instance 'counter'\\n"
    _fake_verilator(monkeypatch, path, warning)
    assert not bake.run(["counter", "lint"])
    assert_in_stderr(capfd, "PASSED: 0 error(s), 1 warning(s)")
    report = Path("work/counter/lint/output/lint.md").read_text()
    assert "| WIDTHTRUNC | counter.sv:18 | counter | Operator ASSIGNDLY expects 4 bits |" in report
    assert bake.run(["counter", "lint", "-f", "-o", "lint.strict=True"])
    assert_in_stderr(capfd, "(warnings fail: strict)")

    _fake_verilator(monkeypatch, path, "%Error: /x/counter.sv:3:1: syntax error\\n"
                                       "%Error: Exiting due to 1 error(s)\\n", code=1)
    assert bake.run(["counter", "lint", "-f"])
    assert_in_stderr(capfd, "FAILED: 1 error(s), 0 warning(s)")
    summary = json.loads(Path("work/counter/lint/summary.json").read_text())
    assert summary["error"] == "counter.sv:3: syntax error"

    _fake_verilator(monkeypatch, path, "", code=2)
    assert bake.run(["counter", "lint", "-f"])
    assert_in_stderr(capfd, "verilator exited with 2 and reported no error")


def test_lint_refuses_a_block_without_rtl_or_with_a_missing_file(bake, capfd, project):
    project("lint")
    assert bake.run(["no_rtl", "lint", "-n"])
    assert_in_stderr(capfd, "Step lint for block 'no_rtl': the block has no RTL files.")
    assert bake.run(["counter", "lint", "-n", "-o", "lint.rules=rules.vlt"])
    assert_in_stderr(capfd, "config.lint.rules names rules.vlt, which is not an absolute path")
    assert bake.run(["counter", "lint", "-n", "-o", "lint.rules=/nonexistent/rules.vlt"])
    assert_in_stderr(capfd, "config.lint.rules names /nonexistent/rules.vlt, which does not exist.")


@verilator_required
def test_lint_with_verilator(bake, capfd, project):
    """Verilator itself: the waiver holds, the black box's warnings are not
    reported, a file that does not parse is an error."""
    project("lint")
    assert not bake.run(["counter", "lint"])
    report = Path("work/counter/lint/output/lint.md").read_text()
    assert "WIDTHTRUNC" in report
    assert "'spare'" not in report and "vendor_model" not in report
    assert "lint_off -rule WIDTHTRUNC" in Path("work/counter/lint/output/waivers.vlt").read_text()
    assert bake.run(["broken", "lint"])
    assert_in_stderr(capfd, "FAILED: 1 error(s)")


# --- sta ---------------------------------------------------------------------

STA_MET = "setup worst 1.25 u_b/D\\nhold worst 0.12 u_b/D\\n"


def _sta_project(monkeypatch, path, paths=STA_MET, checks="", setup="", log="", code=0):
    """The sta project with its stand-in yosys and sta ahead on PATH."""
    monkeypatch.setenv("STA_PROJECT", str(path))
    monkeypatch.setenv("PATH", f"{path / 'fake_bin'}:{os.environ['PATH']}")
    for name, value in (("PATHS", paths), ("CHECKS", checks), ("SETUP", setup), ("LOG", log), ("EXIT", str(code))):
        monkeypatch.setenv(f"FAKE_STA_{name}", value)


def _spef_nets(path):
    """{net: its lines} of a SPEF file the flow wrote."""
    with gzip.open(path, "rt") as f:
        sections = f.read().split("*D_NET ")[1:]
    return {s.split()[0]: s.splitlines() for s in sections}


def test_sta_times_an_implemented_block(bake, capfd, project, monkeypatch):
    """impl-sta: the block on its netlist and parasitics, with the
    constraints impl wrote, no Yosys and no SPEF of the flow's own. It is
    handed on as it came: impl-sta-publish releases it, and release-sta times
    the release."""
    path = project("sta")
    _sta_project(monkeypatch, path)
    (path / "fake_bin" / "yosys").write_text("#!/bin/sh\nexit 1\n")
    assert not bake.run(["stage", "impl-sta"])
    work = Path("work/stage/impl-sta")
    variables = json.loads((work / "bake_vars.json").read_text())
    assert variables["BAKE_TOP"] == "stage"
    assert variables["BAKE_DESIGN_VERILOG_FILES"] == []
    assert variables["BAKE_STA_CORNERS"] == ["TT", "SS"]
    assert [b["cell"] for b in variables["BAKE_STA_BLOCKS"]] == ["stage"]
    assert [Path(f).name for f in variables["BAKE_STA_LIBERTY"]["TT"]] == ["cells.lib"]
    output = Path("work/stage/impl/output").resolve()
    assert variables["BAKE_SDC_FILES"] == [str(output / "stage.sdc")]
    script = (work / "SS.tcl").read_text()
    assert f"set sta(spef) {{{output / 'stage.SS.spef.gz'}}}" in script
    assert f"set sta(netlists) [list {{{output / 'stage.v'}}}]" in script
    assert "set sta(late) {1.1}" in script
    assert json.loads((work / "summary.json").read_text())["status"] == "passed"

    assert not bake.run(["stage", "impl-sta-publish", "-o", "publish.name=v1"])
    assert not bake.run(["stage", "release-sta", "-o", f"release.path={path / 'releases'}",
                         "-o", "release.use.stage=v1"])
    released = json.loads(Path("work/stage/release-sta/bake_vars.json").read_text())
    assert "/releases/" in released["BAKE_SDC_FILES"][0]
    assert "/releases/" in released["BAKE_STA_BLOCKS"][0]["parasitics"]["TT"]


def test_sta_of_a_block_needs_the_constraints(bake, capfd, project, monkeypatch):
    """impl names the SDC file its flow may write: the sta flow says so when
    it did not."""
    _sta_project(monkeypatch, project("sta"))
    monkeypatch.setenv("STA_NO_SDC", "1")
    assert bake.run(["stage", "impl-sta"])
    assert_in_stderr(capfd, "stage.sdc does not exist (for an implemented block, its impl flow writes them)")


def test_sta_hands_the_flow_the_blocks(bake, capfd, project, monkeypatch):
    """sta gives its flow each implemented block's netlist and, per corner,
    its parasitics, with the derates, wire estimates and scripts."""
    _sta_project(monkeypatch, project("sta"))
    assert not bake.run(["chain", "sta"])
    variables = json.loads(Path("work/chain/sta/bake_vars.json").read_text())
    assert variables["BAKE_STA_CORNERS"] == ["TT", "SS"]        # FF: no parasitics
    assert variables["BAKE_STA_DERATES"] == {"TT": [1.0, 1.0], "SS": [0.9, 1.1]}
    stage, = variables["BAKE_STA_BLOCKS"]
    assert (stage["block"], stage["cell"]) == ("stage", "stage")
    assert stage["netlist"].endswith("stage/impl/output/stage.v")
    assert stage["parasitics"]["SS"].endswith("stage/impl/output/stage.SS.spef.gz")
    assert [Path(f).name for f in variables["BAKE_STA_LIBERTY"]["TT"]] == ["cells.lib"]
    assert variables["BAKE_STA_NET_CAPS"] == {"stage:q_*": 0.02}
    assert "set sta(late) {1.1}" in Path("work/chain/sta/SS.tcl").read_text()


def test_sta_joins_the_wires_of_the_blocks(bake, project, monkeypatch):
    """The built-in flow writes one SPEF file for the top: a net inside a
    block under its instance, one that leaves it joined to its part in the
    next block, in pF, with couplings to ground and the estimated wire."""
    _sta_project(monkeypatch, project("sta"))
    assert not bake.run(["chain", "sta"])
    nets = _spef_nets("work/chain/sta/top.TT.spef.gz")
    first, second = (f"gen_stages\\[{i}\\]\\.u_stage" for i in (0, 1))
    assert set(nets) == {f"{s}/{n}" for s in (first, second) for n in ("n1", "clk_ff")} | {"clk", "d", "q", "tap[0]"}
    assert nets[f"{first}/n1"][0] == f"{first}/n1 0.05"
    # 100 fF in the first stage, 30 in the second, 20 between them
    link = nets["tap[0]"]
    assert link[0] == "tap[0] 0.15"
    assert {f"*I {first}/u_ff:Q O", f"*I {second}/u_buf:A I", "*P tap[0] O"} <= set(link)
    # The clock goes through both stages: one net from the port to both
    assert {"*P clk I", f"*I {first}/u_clk:A I", f"*I {second}/u_clk:A I"} <= set(nets["clk"])


def test_sta_verdict(bake, capfd, project, monkeypatch):
    """Failing timing is a result, in summary.json and sta.json; the step
    completes."""
    path = project("sta")
    _sta_project(monkeypatch, path)
    assert not bake.run(["chain", "sta"])
    assert json.loads(Path("work/chain/sta/summary.json").read_text())["status"] == "passed"

    _sta_project(
        monkeypatch, path,
        paths=STA_MET + "setup worst -0.3 u_c/D\\nsetup failing -0.3 u_c/D\\nsetup failing -0.1 u_d/D\\n",
        checks="max slew\\n\\nPin  Limit  Slew  Slack\\n----\\nu_a/Q  0.1  0.3  -0.2 (VIOLATED)\\n"
               "u_a/a_long_name\\n  0.1  0.5  -0.4 (VIOLATED)\\n",
        setup="Warning: There are 3 unconstrained endpoints.\\n")
    assert not bake.run(["chain", "sta", "-f"])
    view = json.loads(Path("work/chain/sta/output/sta.json").read_text())["views"]["TT"]
    assert view["setup"] == {"wns": -0.3, "tns": -0.4, "failing": 2, "endpoint": "u_c/D"}
    assert view["max_transition"] == {"wns": -0.4, "failing": 2, "pin": "u_a/a_long_name"}
    summary = json.loads(Path("work/chain/sta/summary.json").read_text())
    assert summary["status"] == "failed"
    assert any(n.startswith("TT: 3 unconstrained endpoint(s)") for n in summary["notes"])


def test_sta_fails_when_nothing_is_timed_or_a_tool_fails(bake, capfd, project, monkeypatch):
    path = project("sta")
    _sta_project(monkeypatch, path, paths="setup worst 1.25 u_b/D\\n")
    assert bake.run(["chain", "sta"])
    assert_in_stderr(capfd, "corner TT: no path has a hold check, so there is no verdict")
    assert json.loads(Path("work/chain/sta/summary.json").read_text())["status"] == "failed"

    _sta_project(monkeypatch, path, log="Error: chain.sdc, 1 invalid command name", code=1)
    assert bake.run(["chain", "sta", "-f"])
    assert_in_stderr(capfd, "sta exited with 1: Error: chain.sdc, 1 invalid command name")


def test_sta_needs_the_parasitics(bake, capfd, project, monkeypatch):
    """impl names the SPEF files its flow may write: the sta flow says so
    when it did not."""
    _sta_project(monkeypatch, project("sta"))
    monkeypatch.setenv("STA_NO_SPEF", "1")
    for command in (["stage", "impl-sta"], ["chain", "sta"]):
        assert bake.run(command)
        assert_in_stderr(capfd, "block stage has no parasitics for corner TT: its impl flow did not write")


@pytest.mark.parametrize("block, setting, message", [
    ("no_sdc", "", "has no constraints: give the top's (sdc_files=...)"),
    ("only_rtl", "", "the block is RTL and includes no implemented block with parasitics"),
    ("stage", "", "Time it once implemented (bake stage impl-sta)"),
    ("chain", 'config.sta.derates["TT"] = [1.05, 1.0]', "expected [early, late], two factors with early at most late"),
    ("chain", 'config.sta.derates["TT"] = 0.9', "config.sta.derates has 0.9 for corner 'TT'"),
    ("chain", 'config.sta.corners = ["FF"]', "no parasitics for corner 'FF': stage."),
    ("chain", 'config.sta.scripts["chain"] = ["extra.tcl"]', "extra.tcl, which is not an absolute path"),
    ("chain", 'config.sta.scripts["chain"] = ["/nonexistent.tcl"]', "/nonexistent.tcl, which does not exist"),
])
def test_sta_refuses(bake, capfd, project, block, setting, message):
    project("sta")
    with open("manifest", "a", encoding="utf-8") as f:
        f.write(setting + "\n")
    assert bake.run([block, "sta", "-n"])
    assert_in_stderr(capfd, message)


@opensta_required
def test_sta_with_opensta(bake, capfd, project, monkeypatch):
    """The tools themselves. The delays of cells.lib are linear in the load,
    so a stage drives the next one in 0.2 ns and 1 ns for each of the 0.152
    pF between them: the wires of both, the estimate and the input pin."""
    monkeypatch.setenv("STA_PROJECT", str(project("sta")))
    assert not bake.run(["chain", "sta"])
    work = Path("work/chain/sta")
    summary = json.loads((work / "summary.json").read_text())
    assert summary["status"] == "passed"
    assert not [n for n in summary["notes"] if "parasitics" in n]
    for corner, delay in (("TT", 0.352), ("SS", 0.352 * 1.1)):
        report = (work / "reports" / f"stage_to_stage.{corner}.txt").read_text()
        line, = (row for row in report.splitlines() if row.endswith("gen_stages[0].u_stage/u_ff/Q (DFF)"))
        assert float(line.split()[0]) == pytest.approx(0.152, abs=1e-4)
        assert float(line.split()[2]) == pytest.approx(delay, abs=5e-4)

    # A stage alone: the data arrive 0.5 ns after a virtual clock 0.3 ns late,
    # and take 0.1 + 0.052 ns; the flop's clock takes 0.1 + 0.012 ns. The late
    # paths are 1.1 times slower at SS, the clock's early one 0.9
    assert not bake.run(["stage", "impl-sta"])
    views = json.loads(Path("work/stage/impl-sta/output/sta.json").read_text())["views"]
    assert views["TT"]["setup"]["wns"] == pytest.approx(2 + 0.112 - 0.05 - 0.952, abs=1e-3)
    assert views["SS"]["setup"]["wns"] == pytest.approx(2 + 0.9 * 0.112 - 0.05 - 0.8 - 1.1 * 0.152, abs=1e-3)
    assert views["TT"]["setup"]["endpoint"] == "u_ff/D"

    assert not bake.run(["chain_fast", "sta"])
    view = json.loads(Path("work/chain_fast/sta/output/sta.json").read_text())["views"]["TT"]
    assert view["setup"]["failing"] == 1 and view["max_transition"]["failing"] == 3
    assert bake.run(["chain_unclocked", "sta"])
    assert_in_stderr(capfd, "no path has a setup check")
    assert bake.run(["chain_logic", "sta"])
    assert_in_stderr(capfd, "the top chain has logic of its own ($not)")


@pytest.mark.parametrize("manifest, message", [
    ('block(name="both", top="top", rtl_files=["../rtl/top.v"], netlist_files=["../rtl/block.v"])',
     "Block 'both': netlist_files is not a block() argument: block() declares RTL. "
     "Declare an implemented block with macro() and include it."),
    ('lib(name="cells", netlist_files=["../rtl/block.v"])\n'
     'block(name="top", top="top", includes=["cells"], rtl_files=["../rtl/top.v"])',
     "Block 'top' includes 'cells', which is a lib(): a cell library is named in libs=, "
     "not included."),
    ('macro(name="m", top="block", netlist_files=["../rtl/block.v"])\n'
     'block(name="top", top="top", libs=["m"], rtl_files=["../rtl/top.v"])',
     "Block 'top': libs= names 'm', which is a macro(), not a cell library. "
     "Include it instead: includes=[\"m\"]."),
])
def test_lib_and_macro_roles_enforced(bake, capfd, project, manifest, message):
    """A netlist is declared with lib() (a cell library, named in libs=) or
    macro() (an implemented block, included); each is refused in the
    other's place, and block() takes RTL only."""
    project("macro")
    Path("manifest").write_text("from bake import block, lib, macro\n" + manifest + "\n")
    assert bake.run(["top", "tmr", "-n"])
    assert message in capfd.readouterr().err


def test_include_kind_checked_on_load(bake, capfd, project):
    """An include whose recipe hands a step a kind it does not take is
    refused once all manifests are loaded, before anything is elaborated."""
    project("hier_bad_kind")
    assert bake.run([])
    assert_in_stderr(capfd, "Block 'top' includes 'macro' with recipe 'tmr': step tmr takes rtl, "
                            "and 'macro' is lib.")


def test_custom_kind(bake, capfd, project):
    """A kind of design defined by a manifest is listed with its kind and its
    step's signature, merges with its own kind through an include, is turned
    into RTL by its step as a dependency, and is refused by a step that does
    not take it, with the step that would convert it."""
    project("custom_kind")
    assert not bake.run([])
    assert_stderr(capfd, expect=["- tables  (table)", "- top  (needs tables gen: not built)",
                                 "- gen  (table -> rtl)"])
    assert not bake.run(["top", "vrf"])
    assert "Running gen on block tables (dependency of top)" in stderr(capfd)
    generated = Path("work/tables/gen/output/tables.v").read_text()
    assert generated.index("table.txt") < generated.index("extra.txt")   # the include's first
    design = next(ln for ln in vrf_run_sh("top", "top_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert "work/tables/gen/output/tables.v" in design and "rtl/top.v" in design
    assert bake.run(["tables", "impl", "-n"])
    assert_in_stderr(capfd, "Step impl cannot run on block 'tables': impl takes rtl, and the block is table. "
                            "A step that turns table into rtl: gen (e.g. recipe gen-impl).")


def test_custom_kind_include_refused(bake, capfd, project, monkeypatch):
    """Including a design as it is into a block that cannot take its kind is
    refused on load, suggesting the step that converts it."""
    monkeypatch.setenv("BAKE_TEST_BAD_INCLUDE", "1")
    project("custom_kind")
    assert bake.run([])
    # The captured log is compared as a repr, which escapes ' once " occurs.
    assert_stderr(capfd, expect=["is rtl and cannot include", "which is table. Include it with a recipe "
                                 'that turns it into rtl or lib, e.g. {"table": "gen"}.'])


def test_custom_spec_argument_typo(bake, capfd, project):
    """A spec a manifest defines reports a misspelled argument like block() does."""
    project("custom_kind_typo")
    assert bake.run([])
    assert_in_stderr(capfd, "note(): unknown argument 'txt' (did you mean 'text'?)")


def test_impl_refuses_include_without_abstracts(bake, capfd, project):
    """impl on a block whose implemented sub-block has no LEF/Liberty (the
    stand-in flow writes none) is refused with the reason."""
    project("hier")
    assert bake.run(["top2", "impl"])
    assert_stderr(capfd, expect=["needs abstracts"], expect_not=["Traceback"])
    assert not Path("work").exists()


def test_dry_run_reports_plan(bake, capfd, project):
    """-n reports dependency and own steps without executing anything."""
    project("hier")
    assert not bake.run(["top2", "vrf", "-n"])
    assert_stderr(capfd, expect=[
        "would run:         block impl  (dependency of top2)",
        "would run:         top2 vrf",
        "Dry run",
    ])
    assert not Path("work").exists()
    assert not bake.run(["top2", "vrf"])
    assert not bake.run(["top2", "vrf", "-n"])
    assert_stderr(capfd, expect=[
        "up to date:        block impl  (dependency of top2)",
        "would run:         top2 vrf",          # vrf declares no outputs
    ])


def test_dry_run_blocked_recipe_exits_nonzero(bake, capfd, project):
    """-n on a recipe a step refuses reports the reason and exits 1."""
    project("hier")
    assert bake.run(["top2", "impl", "-n"])
    assert_in_stderr(capfd, "needs abstracts")


@tmrg_required
def test_include_tmr_impl_builds_dependency(bake, capfd, project):
    """A tmr-impl dependency chain is built on demand."""
    project("hier")
    assert not bake.run([])
    assert_in_stderr(capfd, "needs block tmr-impl: not built")
    assert not bake.run(["top3", "dummy"])
    assert Path("work/block/tmr-impl/output/blockTMR.v").is_file()


# ===========================================================================
# Tests — CLI flags: populate (-p), force (-f), options (-o)
# ===========================================================================

def test_populate_flag_creates_flow_dir_only(bake, project):
    """-p populates the flow skeleton without executing the flow: flow/ exists
    afterwards, work/ does not."""
    project("sample")
    assert not bake.run(["sample_target", "impl", "-p"])
    assert Path("flow/sample_target/impl").is_dir()
    assert not Path("work/sample_target/impl/output").exists()


def test_run_uses_the_flow_itself_without_copy(bake, capfd, project):
    """Without -p, a step runs its flow from the flow's own directory and
    copies nothing into flow/."""
    project("sample")
    assert not bake.run(["sample_target", "vrf"])
    assert not Path("flow").exists()
    assert_in_stderr(capfd, "Flow: 'dummy_vrf' from")
    assert "sample_tb.v" in vrf_run_sh()


def test_populate_last_step_of_longer_recipe(bake, project):
    """impl-vrf -p copies the flow of the gate-level vrf only; impl keeps
    running its flow itself."""
    project("sample")
    assert not bake.run(["sample_target", "impl-vrf", "-p"])
    assert Path("flow/sample_target/impl-vrf/sample_test/run.sh.tpl").is_file()
    assert not Path("flow/sample_target/impl").exists()


def test_populated_copy_is_used_and_recorded(bake, capfd, project):
    """-p writes the copy and its record; the step runs the copy from then on."""
    project("sample")
    assert not bake.run(["sample_target", "vrf", "-p"])
    copy_dir = Path("flow/sample_target/vrf/sample_test")
    record = json.loads((copy_dir / ".bake_flow.json").read_text())
    assert record["flow"] == "dummy_vrf" and record["git"] is None and len(record["digest"]) == 64
    script = copy_dir / "run.sh.tpl"
    script.write_text(script.read_text() + "echo CUSTOMISED\n")
    assert not bake.run(["sample_target", "vrf"])
    assert_in_stderr(capfd, "Flow: the block's copy in")
    assert "CUSTOMISED" in vrf_run_sh()
    assert not Path("work/sample_target/vrf/sample_test/.bake_flow.json").exists()


def test_populated_copy_outdated_warning(bake, capfd, project):
    """A change to the flow after -p is reported at every run, with what to
    do: delete an untouched copy, merge into an edited one and record it
    with -p, after which the warning stops."""
    project("sample")
    assert not bake.run(["sample_target", "vrf", "-p"])
    flow_script = Path("../flows/vrf/run.sh.tpl")
    flow_script.write_text(flow_script.read_text() + "echo FLOW_FIX\n")
    capfd.readouterr()
    assert not bake.run(["sample_target", "vrf"])
    assert_stderr(capfd, expect=["has changed since its copy", "never modified: delete it"])
    copy_script = Path("flow/sample_target/vrf/sample_test/run.sh.tpl")
    copy_script.write_text(copy_script.read_text() + "echo CUSTOMISED\n")
    assert not bake.run(["sample_target", "vrf"])
    assert_stderr(capfd, expect=["Merge the changes into the copy", "bake sample_target vrf -t sample_test -p"])
    assert not bake.run(["sample_target", "vrf", "-p"])
    assert_in_stderr(capfd, "is left as it is, and recorded")
    assert "CUSTOMISED" in copy_script.read_text()
    assert not bake.run(["sample_target", "vrf"])
    assert_not_in_stderr(capfd, "has changed since")


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_populated_copy_records_git_commit(bake, capfd, project, tmp_run_dir):
    """In a git repository the record keeps the flow's commit and whether it
    was clean, and the warning shows how to see what changed since."""
    import subprocess

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       cwd=tmp_run_dir, check=True, capture_output=True)

    project("sample")
    git("init", "-q")
    git("add", "test/projects/flows")
    git("commit", "-qm", "flows")
    assert not bake.run(["sample_target", "vrf", "-p"])
    record = json.loads(Path("flow/sample_target/vrf/sample_test/.bake_flow.json").read_text())
    assert record["git"]["path"] == "test/projects/flows/vrf" and record["git"]["dirty"] is False
    assert record["git"]["repo"] is None
    flow_script = Path("../flows/vrf/run.sh.tpl")
    flow_script.write_text(flow_script.read_text() + "echo FLOW_FIX\n")
    assert not bake.run(["sample_target", "vrf"])
    assert_stderr(capfd, expect=[f"(commit {record['git']['commit'][:12]})",
                                 f"diff {record['git']['commit'][:12]} -- test/projects/flows/vrf"])


def test_copy_without_record_and_switched_flow(bake, capfd, project):
    """A copy from an older bake has no record: the run says changes cannot be
    detected, and -p records it. A copy of another flow than the step's is
    reported."""
    project("sample")
    shutil.copytree("../flows/vrf", "flow/sample_target/vrf/sample_test")
    assert not bake.run(["sample_target", "vrf"])
    assert_in_stderr(capfd, "no populate record")
    assert not bake.run(["sample_target", "vrf", "-p"])
    assert Path("flow/sample_target/vrf/sample_test/.bake_flow.json").is_file()
    assert bake.run(["sample_target", "vrf", "-o", "vrf.flow=failing_vrf"])
    assert_in_stderr(capfd, "was populated from flow 'dummy_vrf', but vrf now uses flow 'failing_vrf'")


def test_populate_excludes_other_modes(bake, capfd, project):
    """-p only copies a flow: combined with -n, -i, -f, -c or -r it is a usage error."""
    project("sample")
    for flag in ("-n", "-i", "-f", "-c", "-r"):
        assert bake.run(["sample_target", "vrf", "-p", flag]) == 2
    assert not Path("flow").exists()


def test_force_flag_reruns_up_to_date_step(bake, capfd, project):
    project("sample")
    assert not bake.run(["sample_target", "impl"])
    assert not bake.run(["sample_target", "impl", "-v"])
    assert_in_stderr(capfd, "up-to-date")
    assert not bake.run(["sample_target", "impl", "-f", "-v"])
    assert_not_in_stderr(capfd, "up-to-date")


def test_option_malformed_errors(bake, capfd, project):
    """-o without section.attribute=value is a clean error, not a traceback."""
    project("sample")
    assert bake.run(["sample_target", "vrf", "-o", "nodothere"]) == 1
    assert_stderr(capfd, expect=["Malformed option", "nodothere"], expect_not=["Traceback"])
    assert not Path("work").exists()


def test_option_unknown_section_errors(bake, capfd, project):
    project("sample")
    assert bake.run(["sample_target", "vrf", "-o", "vrv.simulator=stub"]) == 1
    assert_stderr(capfd, expect=["unknown config section", "vrv"], expect_not=["Traceback"])


def test_option_unknown_attribute_errors(bake, capfd, project):
    project("sample")
    assert bake.run(["sample_target", "vrf", "-o", "vrf.simulatr=stub"]) == 1
    # The known attributes are listed with the error.
    assert_stderr(capfd, expect=["config.vrf has no attribute", "simulatr", "simulator"],
                  expect_not=["Traceback"])


def test_option_string_and_bool_applied(bake, project):
    """-o sets a string attribute and converts to bool where the attribute is one."""
    project("sample")
    assert not bake.run(["sample_target", "vrf", "-o", "vrf.simulator=stub", "-o", "bake.interactive=true"])
    assert "SIM=stub INTERACTIVE=1" in vrf_run_sh()


def test_option_bad_bool_errors(bake, capfd, project):
    project("sample")
    assert bake.run(["sample_target", "vrf", "-o", "bake.interactive=maybe"]) == 1
    assert_in_stderr(capfd, "config.bake.interactive takes a boolean (true or false), not 'maybe'")


def test_option_list_appends(bake, project):
    """-o on a list attribute appends to it."""
    project("sample")
    assert not bake.run(["sample_target", "vrf", "-o", "vrf.options=-a", "-o", "vrf.options=-b"])
    from bake.context import context
    assert context.config.vrf.options == ["-a", "-b"]


def _project_vars():
    """What the options_impl stand-in flow recorded of the project's options."""
    return Path("work/dut/impl/output/vars.txt").read_text().strip()


def test_project_options_reach_flow(bake, project):
    """A project's options reach its blocks' flows as $BAKE_PROJ_*: booleans
    as 1/0, lists space-joined."""
    project("project_options")
    assert not bake.run(["dut", "impl"])
    assert _project_vars() == "WIDTH=8 MODE=small FAST=0 TAGS= RATIO=1.5 SEEN=8"


def test_project_options_set_from_command_line(bake, project):
    """-o without a section sets an option of the project, converted to its
    kind: the manifest sees it while it loads (SEEN), a manifest assigning
    it afterwards keeps the command line's value (FAST) and a list gets
    the items added to its default."""
    project("project_options")
    assert not bake.run(["dut", "impl", "-o", "width=16", "-o", "fast=yes",
                         "-o", "tags=a", "-o", "tags=b", "-o", "ratio=2"])
    assert _project_vars() == "WIDTH=16 MODE=small FAST=1 TAGS=a b RATIO=2.0 SEEN=16"
    from bake.context import context
    options = context.projects["demo"].options
    assert options.width == 16 and options.fast is True and options.tags == ["a", "b"]


def test_project_option_change_reruns_step(bake, capfd, project):
    """A project option is part of the step's fingerprint."""
    project("project_options")
    assert not bake.run(["dut", "impl"])
    assert not bake.run(["dut", "impl"])
    assert_in_stderr(capfd, "up-to-date")
    assert not bake.run(["dut", "impl", "-o", "width=16"])
    assert_not_in_stderr(capfd, "up-to-date")
    assert _project_vars().startswith("WIDTH=16")


@pytest.mark.parametrize("option, message", [
    ("width=12",       "Option '-o width=12': config.proj.width takes one of 8, 16, not 12. "
                       "config.proj.width: Data width in bits."),
    ("width=wide",     "Option '-o width=wide': config.proj.width takes an integer, not 'wide'."),
    ("widht=16",       "project demo has no option 'widht' (did you mean 'width'?). Its options: "
                       "fast, mode, ratio, tags, width (`bake --list-options` describes them)"),
    ("simulator=x",    "project demo has no option 'simulator' (did you mean vrf.simulator?)"),
    ("proj.width=16",  "Option '-o proj.width=16': the project's options take no section: -o width=16."),
    ("prj.width=16",   "unknown config section 'prj'"),
    ("vrf.simulater=x", "config.vrf has no attribute 'simulater' (did you mean 'simulator'?)"),
    ("vrf.flow_options=x", "config.vrf.flow_options is a dictionary, which -o cannot set"),
    ("width",          "Malformed option '-o width': it has no '='"),
    ("a.b c=1",        "Malformed option '-o a.b c=1': the section and the attribute take letters, "
                       "digits and _ only"),
    ("a.b.c=1",        "unknown config section 'a'"),
    ("vrf.simulator.x=1", "config.vrf.simulator is a string, not a dictionary: "
                          "-o vrf.simulator=value sets it"),
])
def test_option_errors_explain(bake, capfd, project, option, message):
    """Every override that cannot be applied stops before anything runs, with
    a message that says what the attribute takes, without a traceback or a
    manifest location (the command line is at fault)."""
    project("project_options")
    assert bake.run(["dut", "impl", "-o", option]) == 1
    out = stderr(capfd)
    assert message in out
    assert "Traceback" not in out and "manifest:" not in out
    assert not Path("work").exists()


def test_option_without_project(bake, capfd, project):
    """-o without a section needs the project to declare options."""
    project("sample")
    assert bake.run(["-o", "simulator=icarus"]) == 1
    assert_in_stderr(capfd, "Option '-o simulator=icarus': the project declares no options "
                            "(did you mean vrf.simulator?). project() in the top manifest declares them")


def test_user_section_set_once_loaded(bake, capfd, project):
    """config.user has no schema: -o sets an attribute a manifest assigned,
    once every manifest has loaded, with a deprecation warning, and names
    the missing one."""
    project("project_options")
    assert not bake.run(["dut", "impl", "-o", "user.label=from_cli"])
    assert_in_stderr(capfd, "setting config.user from the command line is deprecated")
    from bake.context import context
    assert context.config.user.label == "from_cli"
    assert bake.run(["dut", "impl", "-o", "user.nope=1"]) == 1
    assert_in_stderr(capfd, "config.user has no attribute 'nope'")


def test_manifest_assignment_checked_against_option(bake, capfd, project):
    """A manifest assigning a declared option a value of another kind is a
    manifest error at its line."""
    project("options_bad_type")
    assert bake.run([]) == 1
    assert_stderr(capfd, expect=["manifest:21:", "config.proj.width takes an integer, not a string ('16')",
                                 "config.proj.width: Data width in bits."],
                  expect_not=["Traceback"])


def test_option_default_must_be_a_choice(bake, capfd, project):
    project("options_bad_choice")
    assert bake.run([]) == 1
    assert_in_stderr(capfd, "manifest:20: option(4, ...): the default is not one of its choices (8, 16)")


def test_list_options(bake, capfd, project):
    """--list-options shows the project's options, then every section's
    attributes, with their value, where it comes from, its choices and its
    description."""
    project("project_options")
    assert bake.run(["--list-options", "-o", "width=16"]) == 0
    out = stderr(capfd)
    for expected in ("Options of project demo (set one with -o option=value):", "width",
                     "= 16  (set by -o)", "Data width in bits; one of 8, 16",
                     "config.vrf", "simulator", "config.impl", "flow", "(set by a manifest)",
                     "(set by the command line)", "config.bake",
                     "a dictionary: set its keys in a manifest"):
        assert expected in out, expected
    assert out.index("Options of project demo") < out.index("config.bake")
    assert "config.proj" not in out


def test_unknown_config_section_in_manifest(bake, project):
    """Reading a section nobody registered names the known ones and says how
    one comes to exist."""
    project("sample")
    assert not bake.run([])   # loads the built-in steps' sections
    from bake.context import context
    typo = "vfr"
    with pytest.raises(AttributeError) as err:
        getattr(context.config, typo)
    assert "config has no section 'vfr' (did you mean 'vrf'?)" in str(err.value)
    assert "config.register()" in str(err.value) and "project()" in str(err.value)


def _width_of(block):
    """What the width_impl stand-in flow recorded for block, whose work
    directory is next to its manifest."""
    where = {"ip_dut": "ip", "shared_dut": "shared"}.get(block, ".")
    return Path(f"{where}/work/{block}/impl/output/vars.txt").read_text().strip()


def test_subproject_options_are_its_own(bake, project):
    """A manifest that calls project() starts a project of its own: its
    manifests see its options, which its load() sets, its blocks' flows see
    them as $BAKE_PROJ_*, and a manifest without project() belongs to the
    project that loads it."""
    project("subprojects")
    for block in ("top_dut", "ip_dut", "shared_dut"):
        assert not bake.run([block, "impl"])
    assert _width_of("top_dut") == "top_dut WIDTH=8"
    assert _width_of("ip_dut") == "ip_dut WIDTH=16"
    assert _width_of("shared_dut") == "shared_dut WIDTH=8"
    from bake.context import context
    assert list(context.projects) == ["top", "ip"]
    assert context.config.user.ip_width_seen == 16 and context.config.user.shared_width_seen == 8
    assert {b: context.blocks[b].project for b in ("top_dut", "ip_dut", "shared_dut")} == {
        "top_dut": "top", "ip_dut": "ip", "shared_dut": "top"}
    origin = context.projects["ip"].options._bake_book("_bake_origin")
    assert origin == {"width": "load()", "fast": "default"}


def test_subproject_options_follow_their_load(bake, capfd, project):
    """The command line sets the top project's options only; a loaded
    project's come from its load()."""
    project("subprojects")
    assert not bake.run(["ip_dut", "impl", "-o", "width=16"])
    assert _width_of("ip_dut") == "ip_dut WIDTH=32"
    assert bake.run(["ip_dut", "impl", "-o", "fast=true"]) == 1
    assert_in_stderr(capfd, "project top has no option 'fast'. Its options: width")


def test_subproject_runs_alone(bake, project):
    """A project that others load is the top project when bake runs it: the
    command line sets its options."""
    project("subprojects/ip")
    assert bake.run(["--list-options", "-o", "width=6"]) == 0
    from bake.context import context
    assert context.top_project.name == "ip" and context.projects["ip"].options.width == 6
    assert context.config.user.ip_width_seen == 6


def test_blocks_listed_by_project(bake, capfd, project):
    """bake lists the top project's blocks and says how many the others
    have; --all lists every project's, the top one first."""
    project("subprojects")
    assert bake.run([]) == 0
    out = stderr(capfd)
    assert "Available blocks and associated tests of top:" in out
    assert "- top_dut" in out and "- shared_dut" in out and "- ip_dut" not in out
    assert "More blocks: 1 in ip (bake --all lists them)." in out
    assert bake.run(["--all"]) == 0
    out = stderr(capfd)
    assert out.index("tests of top:") < out.index("- top_dut") < out.index("tests of ip:") < out.index("- ip_dut")
    assert "More blocks" not in out
    assert bake.run(["--list-options"]) == 0
    out = stderr(capfd)
    assert "Options of project top (set one with -o option=value):" in out
    assert "Options of project ip" not in out
    assert "More project options: 2 in ip (bake --all lists them)." in out
    assert bake.run(["--list-options", "--all"]) == 0
    out = stderr(capfd)
    assert "Options of project ip (set one with the load() that loads it):" in out
    assert "= 16  (set by load())" in out


def _manifests(path: Path, files: dict) -> None:
    """Write manifest files ({directory: text}) under path and change into it."""
    for rel, text in files.items():
        manifest = path / rel / "manifest"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(text)
    os.chdir(path)


_P = "from bake import block, load, option, project\n"


@pytest.mark.parametrize("files, message", [
    ({".": _P + "load('a')\nproject('p')\n", "a": ""},
     "manifest:3: project() comes before anything that belongs to the project, but this manifest "
     "loads 'a' at manifest:2. Move project() above it."),
    ({".": _P + "project('p', w=1)\nload('a')\n", "a": _P + "x = config.proj.w\nproject('a')\n"},
     "a/manifest:3: project() comes before anything that belongs to the project, but this manifest "
     "reads config.proj at a/manifest:2."),
    ({".": _P + "block(name='b', top='b')\nproject('p')\n"},
     "this manifest declares block 'b' at manifest:2"),
    ({".": _P + "project('p')\nproject('q')\n"},
     "manifest:3: project() is called twice in this manifest; the first call is at manifest:2."),
    ({".": _P + "project('p')\nload('a')\n", "a": _P + "project('p')\n"},
     "a/manifest:2: project('p'): manifest declares a project of that name already"),
    ({".": _P + "project('1p')\n"},
     "project('1p'): a project's name is a letter followed by letters, digits, _ and -."),
    ({".": _P + "project('p', W=1, w=2)\n"},
     "project('p'): options W, w differ in case only"),
    ({".": _P + "project('p', _w=1)\n"},
     "project(): option '_w' starts with '_'"),
    ({".": _P + "project('p')\nload('a', w=1)\n", "a": ""},
     "manifest:3: load('a', w=1): a/manifest calls no project(), so it has no options to set."),
    ({".": _P + "project('p')\nload('a', widht=1)\n", "a": _P + "project('a', width=4)\n"},
     "load() at manifest:3 sets option 'widht' of project a, which has no such option "
     "(did you mean 'width'?). Its options: width."),
    ({".": _P + "project('p')\nload('a', width='x')\n", "a": _P + "project('a', width=4)\n"},
     "load() at manifest:3: config.proj.width takes an integer, not a string ('x')."),
    ({".": _P + "project('p')\nload('a', width=1)\nload('a', width=2)\n", "a": _P + "project('a', width=4)\n"},
     "manifest:4: load('a', width=2) gives project a other options than its first load, "
     "load('a', width=1) at manifest:3: a project is loaded once, with one set of options."),
    ({".": _P + "project('p')\nload('a')\nload('s')\n", "a": _P + "project('a')\nload('../s')\n", "s": ""},
     "manifest:4: load('s'): s/manifest calls no project(), so its blocks belong to the project that "
     "loads it, but project p loads it here and project a at a/manifest:3."),
    ({".": "x = config.proj\n"},
     "manifest:1: config.proj: the top project declares no options."),
    ({".": _P + "project('p')\nconfig.proj = 1\n"},
     "manifest:3: config.proj is the project's options, which project() declares"),
    ({".": "config.register('proj', config.FixedSchemaAttributes())\n"},
     "config.register('proj', ...): config.proj is the project's options"),
])
def test_project_errors_explain(bake, capfd, tmp_path, files, message):
    """A project declared or loaded the wrong way stops bake at the line at
    fault, with what to do instead."""
    _manifests(tmp_path / "proj", files)
    assert bake.run([]) == 1
    out = stderr(capfd)
    assert message in out
    assert "Traceback" not in out


def test_project_loaded_twice_alike(bake, tmp_path):
    """A manifest without project() may be loaded twice by one project, and
    a project twice with the same options."""
    _manifests(tmp_path / "proj", {
        ".": _P + "project('p')\nload('shared')\nload('a', w=1)\nload('a', w=1)\nload('shared')\n",
        "a": _P + "project('a', w=0)\n",
        "shared": "",
    })
    assert bake.run([]) == 0


def test_vrf_delays_is_a_scalar(bake, project):
    """config.vrf.delays names one corner and reaches the template as given."""
    project("sample")
    assert not bake.run(["sample_target", "vrf"])
    assert "DELAY=typ" in vrf_run_sh()
    assert not bake.run(["sample_target", "vrf", "-o", "vrf.delays=min"])
    assert "DELAY=min" in vrf_run_sh()


def test_flow_option_defaults(bake, project):
    """A flow's tpl_defaults expand to $BAKE_FLOW_OPT_*, dict options to one
    variable per key."""
    project("sample")
    assert not bake.run(["sample_target", "vrf"])
    assert "SPEED=slow TIE_HI= TIE_LO='" in vrf_run_sh()


def test_flow_option_overrides(bake, project):
    """config.<step>.flow_options overrides the defaults; a partial dict keeps
    the other keys' defaults and a tuple value is space-joined."""
    project("flow_options")
    assert not bake.run(["sample_target", "vrf"])
    assert "SPEED=fast TIE_HI=conb_1 HI TIE_LO='" in vrf_run_sh()


def test_option_sets_one_key_of_a_dictionary(bake, project):
    """-o section.attribute.key=value sets one key of a dictionary attribute
    once the manifests have loaded: over the manifest's whole dictionary,
    keeping its other keys, converted to the kind of the key it replaces."""
    project("override_dict")
    assert not bake.run(["-o", "demo.table.replaced=cli", "-o", "demo.table.new=cli",
                         "-o", "demo.table.number=7", "-o", "demo.table.core@v1=x"])
    from bake.context import context
    assert context.config.demo.table == {"kept": "manifest", "replaced": "cli", "number": 7,
                                         "new": "cli", "core@v1": "x"}


@pytest.mark.parametrize("option, message", [
    ("demo.count.x=1",   "config.demo.count is an integer, not a dictionary: -o demo.count=value sets it"),
    ("demo.table=x",     "config.demo.table is a dictionary, which -o cannot set as a whole: "
                         "set one of its keys with -o demo.table.<key>=value"),
    ("demo.table.number=many", "config.demo.table['number'] takes an integer, not 'many'"),
])
def test_option_dictionary_key_errors(bake, capfd, project, option, message):
    project("override_dict")
    assert bake.run(["-o", option]) == 1
    assert message in stderr(capfd)


# ===========================================================================
# Tests — test selection
# ===========================================================================

def test_multiple_tests_require_explicit_t(bake, capfd, project):
    project("two_tests")
    assert bake.run(["dut", "vrf"])
    assert_in_stderr(capfd, "Use -t")


def test_wrong_test_name_errors(bake, capfd, project):
    project("two_tests")
    assert bake.run(["dut", "vrf", "-t", "nonexistent_test"])
    assert_in_stderr(capfd, "No such test")


def test_vrf_no_tests_defined_errors(bake, capfd, project):
    project("no_tests")
    assert bake.run(["notested", "vrf"])
    assert_in_stderr(capfd, "has no tests")


def test_unknown_step_in_recipe_errors(bake, capfd, project):
    project("sample")
    assert bake.run(["sample_target", "vrf-bogus"])
    assert_in_stderr(capfd, "bogus")


# ===========================================================================
# Tests — environments, templates, output directory
# ===========================================================================

def test_env_three_level_inheritance(bake, project):
    """Files from a three-level env chain (env -> env -> test) all reach the vrf step."""
    project("env_chain")
    assert not bake.run(["dut", "vrf"])
    run_sh = vrf_run_sh("dut", "leaf_test")
    assert "base.v" in run_sh and "mid.v" in run_sh and "leaf.v" in run_sh


def test_test_inherits_target_from_env(bake, capfd, project):
    """A test that includes an env with a target is listed under that block
    and runnable without naming the target itself."""
    project("env_target_inherit")
    assert not bake.run()
    assert_in_stderr(capfd, "    - leaf_test")
    assert not bake.run(["dut", "vrf"])
    assert Path("work/dut/vrf/leaf_test").is_dir()


def test_vrf_runtime_options_reach_flow(bake, project):
    """vrf_runtime_options merge from the env and the test, config.vrf.runtime_options
    follow; the shared build directory sits next to the tests' work directories."""
    project("runtime_options")
    assert not bake.run(["dut", "vrf", "-t", "plus_test", "-o", "vrf.runtime_options=+FROM_CLI=3"])
    run_sh = vrf_run_sh("dut", "plus_test")
    assert "RUNTIME=+FROM_ENV=1 +FROM_TEST=2 +FROM_CLI=3 " in run_sh
    assert f"BUILD_DIR={Path('work/dut/vrf/_build').resolve()}" in run_sh
    vars_json = json.loads(Path("work/dut/vrf/plus_test/bake_vars.json").read_text())
    assert vars_json["BAKE_SIM_OPTIONS"] == ["-build_opt"]


def test_vrf_runtime_options_unknown_simulator_errors(bake, capfd, project):
    project("runtime_options")
    assert bake.run(["dut", "vrf", "-t", "bad_sim_test"]) == 1
    assert_in_stderr(capfd, "Simulator 'nosim' (in vrf_runtime_options)")


def test_vrf_test_named_like_build_dir_errors(bake, capfd, project):
    project("runtime_options")
    assert bake.run(["dut", "vrf", "-t", "_build"]) == 1
    assert_in_stderr(capfd, "the name is reserved")


def test_vrf_clean_removes_shared_builds(bake, project):
    """-c on a test removes its work directory and the builds shared by the
    block's tests, so -r rebuilds from scratch."""
    project("runtime_options")
    assert not bake.run(["dut", "vrf", "-t", "plus_test"])
    Path("work/dut/vrf/_build/abc").mkdir(parents=True)
    assert not bake.run(["dut", "vrf", "-t", "plus_test", "-c"])
    assert not Path("work/dut/vrf/plus_test").exists()
    assert not Path("work/dut/vrf/_build").exists()


def test_vrf_xcelium_gui_builds_in_test_dir(bake, project, monkeypatch, tmp_path):
    """A batch Xcelium run builds in the shared build and runs from it (-R);
    an interactive one builds and runs in one xrun in the test's directory,
    so that the GUI's Reinvoke rebuilds what changed."""
    calls = tmp_path / "xrun_calls"
    monkeypatch.setenv("PATH", f"{project('xcelium_build') / 'fake_bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_XRUN_LOG", str(calls))

    assert not bake.run(["dut", "vrf", "-t", "plain"])
    build, run = calls.read_text().splitlines()
    assert "-elaborate" in build.split() and "-R" in run.split()
    assert Path("work/dut/vrf/_build").is_dir()

    calls.unlink()
    shutil.rmtree("work/dut/vrf/_build")
    assert not bake.run(["dut", "vrf", "-t", "plain", "-i", "-f"])
    (gui,) = calls.read_text().splitlines()
    assert "-gui" in gui.split() and "-R" not in gui.split() and "-elaborate" not in gui.split()
    assert "-xmlibdirname" not in gui.split()
    assert not Path("work/dut/vrf/_build").exists()


def test_tpl_custom_variable_expanded(bake, project):
    """A config.bake.tpl_dict variable is substituted into .tpl files."""
    project("tpl_var")
    assert not bake.run(["dut", "impl"])
    run_sh = Path("work/dut/impl/run.sh").read_text()
    assert "hello_bake" in run_sh and "${BAKE_CUSTOM_VAR}" not in run_sh


def test_bake_vars_json_keeps_lists(bake, project):
    """Every run writes the template variables to bake_vars.json, lists kept
    as lists, and hands the flow its path in $BAKE_VARS; a path with a space
    is one entry there, while the template variable is space-joined."""
    import json
    project("spaces")
    assert not bake.run(["sample_target", "impl"])
    work = Path("work/sample_target/impl")
    v = json.loads((work / "bake_vars.json").read_text())
    assert v["BAKE_TOP"] == "sample"
    assert [Path(f).name for f in v["BAKE_DESIGN_VERILOG_FILES"]] == ["sample.v", "base.v"]
    assert " " in v["BAKE_DESIGN_VERILOG_FILES"][0]
    files = (work / "output/files.txt").read_text().splitlines()
    assert files == v["BAKE_DESIGN_VERILOG_FILES"]


def test_tpl_undefined_variable_in_flow_errors(bake, capfd, project):
    """A .tpl file referencing an undefined $BAKE_ variable surfaces as an error."""
    project("tpl_undefined")
    assert bake.run(["m", "impl"])
    assert_in_stderr(capfd, "undefined")


# ===========================================================================
# Tests — source templates (*.tpl)
# ===========================================================================

def _sim_file(test, block="core"):
    """The one bench file the stand-in vrf flow was handed."""
    line = [ln for ln in vrf_run_sh(block, test).splitlines() if ln.startswith("echo 'SIM_FILES=")][0]
    return Path(line[len("echo 'SIM_FILES="):-1])


def test_source_template_is_rendered_for_the_flow(bake, project):
    """A source named *.tpl reaches the flow rendered, under its name without
    the suffix: loops and conditions are expanded with the step's template
    variables, and what is not template syntax (a replication's double
    braces, a system task's $) is left as it is."""
    project("source_templates")
    assert not bake.run(["core", "vrf", "-t", "netlist_test"])
    bench = _sim_file("netlist_test")
    assert bench.name == "tb.sv"
    assert Path("work/core/vrf/_build/src").resolve() in bench.parents
    text = bench.read_text()
    assert "//%" not in text and "//#" not in text and "${" not in text
    assert "wire  [7:0] zeros = {{4{1'b0}}, 4'h0};" in text
    assert "  core u_core();" in text
    assert "  assign hit_probe[3] = u_core.gen_regions_1_gen_pixels_1_u_pixel.hit_o;" in text
    assert text.count("$deposit(") == 4 * 3
    assert "    $deposit(u_core.gen_regions_0_gen_pixels_1_u_pixel.counter_reg_1.IQ, 1'b0);" in text

    design = [ln for ln in vrf_run_sh("core", "netlist_test").splitlines() if ln.startswith("echo 'DESIGN=")][0]
    rtl = Path(design[len("echo 'DESIGN="):-1])
    assert rtl.name == "core.v"
    assert "module core();" in rtl.read_text() and "pixel u_pixel_1();" in rtl.read_text()

    variables = json.loads(Path("work/core/vrf/netlist_test/bake_vars.json").read_text())
    assert variables["BAKE_SIM_FILES"] == [str(bench)]


def test_source_template_rendered_alike_is_one_file(bake, project):
    """Tests that render a template to the same text get the same file,
    written once, so they can share a simulation build; a test that renders
    it differently gets a file of its own."""
    project("source_templates")
    assert not bake.run(["core", "vrf", "-t", "rtl_test"])
    bench = _sim_file("rtl_test")
    assert "u_core.gen_regions[1].gen_pixels[0].u_pixel.hit_o" in bench.read_text()
    assert "$deposit" not in bench.read_text()
    written = bench.stat().st_mtime_ns
    assert not bake.run(["core", "vrf", "-t", "rtl_test_again"])
    assert _sim_file("rtl_test_again") == bench
    assert bench.stat().st_mtime_ns == written
    assert not bake.run(["core", "vrf", "-t", "netlist_test"])
    assert _sim_file("netlist_test") != bench


def test_source_template_change_reruns_step(bake, capfd, project):
    """The template is the step's source: editing it makes the step stale,
    and the flow gets the new text."""
    path = project("source_templates")
    assert not bake.run(["core", "impl"])
    assert not bake.run(["core", "impl"])
    assert_in_stderr(capfd, "up-to-date")
    template = path / "core.v.tpl"
    template.write_text(template.read_text().replace("range(2)", "range(3)"))
    future = time.time() + 5
    os.utime(template, (future, future))
    assert not bake.run(["core", "impl"])
    assert_stderr(capfd, expect=["Source files are newer"], expect_not=["up-to-date"])
    variables = json.loads(Path("work/core/impl/bake_vars.json").read_text())
    assert "pixel u_pixel_2();" in Path(variables["BAKE_DESIGN_VERILOG_FILES"][0]).read_text()


@pytest.mark.parametrize("test, line, message", [
    ("undefined_test", 3, "'BAKE_NOBODY_DEFINES_THIS' is undefined"),
    ("syntax_test", 3, "Unexpected end of template"),
])
def test_source_template_error_names_the_line(bake, capfd, project, test, line, message):
    """A template that cannot be rendered is an error naming its file and
    line; the flow does not start."""
    project("source_templates")
    assert bake.run(["core", "vrf", "-t", test])
    assert_stderr(capfd, expect=[f"{test.split('_')[0]}.sv.tpl:{line}: ", message])
    assert not Path(f"work/core/vrf/{test}/run.sh").exists()


def test_source_name_drops_the_template_suffix():
    from bake.step import source_name
    assert source_name("/a/b/tb.sv.tpl") == "tb.sv"
    assert source_name("/a/b/tb.sv") == "tb.sv"


def test_output_dir_override(bake, project):
    """config.bake.output_dir redirects step work output to a custom path."""
    project("output_dir")
    assert not bake.run(["sample_target", "impl"])
    assert Path("custom_out/sample_target/impl/output/sample.v").exists()
    assert not Path("work/sample_target/impl").exists()


def test_scratch_dir_follows_output_dir(bake, project):
    """scratch_dir() is <output_dir>/<name>, taken when used: the manifest
    sets output_dir after the claim, -o moves it, and without one it is
    work/<name> beside the manifest."""
    path = project("scratch_dir")
    assert not bake.run(["top", "impl"])
    assert json.loads(Path("out/top/impl/bake_vars.json").read_text())["BAKE_CACHE"] == \
        str(path / "out" / "cache")
    assert not bake.run(["top", "impl", "-o", "bake.output_dir=moved"])
    assert json.loads(Path("moved/top/impl/bake_vars.json").read_text())["BAKE_CACHE"] == \
        str(path / "moved" / "cache")
    assert not bake.run(["top", "impl", "-o", "out="])
    assert json.loads(Path("work/top/impl/bake_vars.json").read_text())["BAKE_CACHE"] == \
        str(path / "work" / "cache")


@pytest.mark.parametrize("clash, first, second", [
    ("block_before", "block 'cache' at manifest:", "scratch_dir() at manifest:"),
    ("block_after", "scratch_dir() at manifest:", "block 'cache' at manifest:"),
    ("twice", "scratch_dir() at manifest:", "scratch_dir() at manifest:"),
])
def test_scratch_dir_claimed_twice(bake, capfd, project, clash, first, second):
    """A directory of the output directory is claimed once: a block and a
    scratch_dir() of one name are an error in either order, and so are two
    scratch_dir() calls."""
    project("scratch_dir")
    assert bake.run(["-o", f"clash={clash}"])
    assert_stderr(capfd, expect=[f"Directory 'cache' of the output directory is claimed twice: by {first}",
                                 f" and by {second}"], expect_not=["Traceback"])


def test_scratch_dir_bad_name(bake, capfd, project):
    """A scratch_dir() name is one path component."""
    project("scratch_dir")
    assert bake.run(["-o", "clash=bad_name"])
    assert_stderr(capfd, expect=["scratch_dir(): 'a/b' cannot name a directory"],
                  expect_not=["Traceback"])


# ===========================================================================
# Tests — StepData and Recipe (unit)
# ===========================================================================

def test_step_data_copy_is_independent():
    """copy() gives lists and dicts (and lists inside dicts) of their own,
    and copies the data nested in a list (macros)."""
    from bake.step import LibData, RecipePath, RtlData
    data = LibData(vrf_defines=["A"], liberty_files={"TT": ["a.lib"]}, sdf_files={"default": "x.sdf"},
                   recipe_prefix=RecipePath(["tmr"]))
    other = data.copy()
    other.vrf_defines.append("B")
    other.liberty_files["TT"].append("b.lib")
    other.recipe_prefix.append("impl")
    assert data.vrf_defines == ["A"]
    assert data.liberty_files == {"TT": ["a.lib"]}
    assert str(data.recipe_prefix) == "tmr"
    assert other.sdf_files == {"default": "x.sdf"}
    assert type(other) is LibData

    rtl = RtlData(macros=[LibData(netlist_files=["m.v"])])
    rtl.copy().macros[0].netlist_files.append("n.v")
    assert rtl.macros[0].netlist_files == ["m.v"]


def test_step_data_convert_keeps_base_fields():
    """convert() carries identity, test state and bookkeeping to the new kind,
    as copies, and sets the fields it is given."""
    from bake.step import LibData, RecipePath, RtlData
    rtl = RtlData(block="b", top="t", rtl_files=["a.v"], vrf_defines=["SIM"], recipe_prefix=RecipePath(["tmr"]))
    lib = rtl.convert(LibData, netlist_files=["t.v"])
    assert type(lib) is LibData
    assert (lib.block, lib.top, lib.netlist_files, str(lib.recipe_prefix)) == ("b", "t", ["t.v"], "tmr")
    lib.vrf_defines.append("NETLIST")
    assert rtl.vrf_defines == ["SIM"]


def test_step_output_data_does_not_alter_input():
    """A step appending to its output_data leaves its own data untouched, and
    reading output_data twice does not duplicate the addition."""
    from bake.step import Step, StepData

    class Appender(Step):
        name = ""   # not registered
        source_files = []
        output_files = []

        @property
        def output_data(self):
            data = super().output_data
            data.vrf_defines.append("NETLIST")
            return data

    s = Appender(StepData(vrf_defines=["SIM"]))
    assert s.output_data.vrf_defines == ["SIM", "NETLIST"]
    assert s.output_data.vrf_defines == ["SIM", "NETLIST"]
    assert s.data.vrf_defines == ["SIM"]


def test_step_data_isolated_from_manifest(bake, project):
    """Working state is a copy: mutating it never reaches the registered BlockSpec."""
    from bake.context import context
    from bake.step import StepData
    project("sample")
    assert not bake.run([])
    block = context.blocks["sample_target"]
    data = StepData.create(block=block)
    assert data.block == "sample_target" and data.block_dir == block.dir
    data.rtl_files.append("extra.v")
    data.top = "changed"
    assert block.rtl_files == [str(Path("../rtl/sample.v").resolve())]
    assert block.top == "sample"


def test_step_data_extend_list_deduplication():
    """extend() merges rtl_files with parent-first ordering and no duplicates."""
    from bake.step import RtlData
    parent = RtlData(rtl_files=["a.v", "b.v"])
    child  = RtlData(rtl_files=["b.v", "c.v"])
    child.extend(parent)
    assert child.rtl_files == ["a.v", "b.v", "c.v"]


def test_step_data_extend_dict_inheritance():
    """extend() inherits parent dict keys absent in child (vrf_options)."""
    from bake.step import StepData
    parent = StepData(vrf_options={"xcelium": ["-64bit"], "icarus": ["-g2012"]})
    child  = StepData(vrf_options={"icarus": ["-Wall"]})
    child.extend(parent)
    assert child.vrf_options["xcelium"] == ["-64bit"]
    assert "-Wall" in child.vrf_options["icarus"]


def test_step_data_extend_scalar_dict_values():
    """dict fields may hold scalars (vrf_options); the child's value wins when set."""
    from bake.step import StepData
    parent = StepData(vrf_options={"icarus": "-g2012", "vcs": "-full64"})
    child  = StepData(vrf_options={"icarus": "-g2005"})
    child.extend(parent)
    assert child.vrf_options == {"icarus": "-g2005", "vcs": "-full64"}


def test_step_data_extend_lib_into_rtl_is_a_macro():
    """An implemented block included into RTL is kept whole as a macro, and
    brings its cell libraries; RTL cannot be included into a hard block."""
    from bake.step import LibData, RtlData
    parent = RtlData(block="top", rtl_files=["top.v"], libs=["cells_a"])
    sub = LibData(block="sub", netlist_files=["sub.v"], layout_info="sub.lef", libs=["cells_b"])
    parent.extend(sub)
    parent.extend(sub)
    assert parent.macros == [sub] and parent.rtl_files == ["top.v"]
    assert parent.libs == ["cells_b", "cells_a"]
    with pytest.raises(BakeManifestError, match="cannot include"):
        sub.extend(parent)


def test_recipe_objects_are_not_shared():
    """Constructing the same block/recipe twice gives independent objects."""
    from bake.step import Recipe
    a, b = Recipe("x", "impl"), Recipe("x", "impl")
    assert a is not b
    assert a.key == b.key == ("x", "impl")


# ===========================================================================
# Tests — TemplateDictionary validation (unit)
# ===========================================================================

def test_bake_template_leaves_other_dollars_alone():
    """Only $BAKE_* is a placeholder: shell/Tcl variables need no escaping,
    $$ still collapses, and an unknown $BAKE_ name is an error."""
    from bake.step import BakeTemplate
    tpl = BakeTemplate("read_lef $lef ${x} $$y $1 $BAKE_TOP ${BAKE_TOP}_x $bake_top ${BAKE_TOP")
    assert tpl.substitute({"BAKE_TOP": "cnt"}) == "read_lef $lef ${x} $y $1 cnt cnt_x $bake_top ${BAKE_TOP"
    with pytest.raises(KeyError):
        BakeTemplate("$BAKE_NOPE").substitute({"BAKE_TOP": "cnt"})


def test_template_dict_prefix_enforced():
    from bake.context import TemplateDictionary
    d = TemplateDictionary()
    with pytest.raises(BakeConfigError, match="BAKE_"):
        d["NO_PREFIX"] = "value"


def test_template_dict_uppercase_enforced():
    from bake.context import TemplateDictionary
    d = TemplateDictionary()
    with pytest.raises(BakeConfigError):
        d["BAKE_lower_case"] = "value"


def test_template_dict_no_overwrite():
    from bake.context import TemplateDictionary
    d = TemplateDictionary()
    d["BAKE_KEY"] = "first"
    with pytest.raises(BakeConfigError):
        d["BAKE_KEY"] = "second"


# ===========================================================================
# Tests — the reference PDK manifest and the impl flow on sky130
# ===========================================================================

def test_sky130_manifest_requires_pdk_root(bake, capfd, project, monkeypatch):
    """Without PDK_ROOT the reference PDK manifest fails to load with a clear message."""
    monkeypatch.delenv("PDK_ROOT", raising=False)
    project("sky130")
    assert bake.run(["-l"])
    assert_in_stderr(capfd, "PDK_ROOT is not set")


@sky130_required
def test_sky130_libs_listed(bake, capfd, project):
    """Loading the reference PDK manifest registers the sky130 libraries."""
    project("sky130")
    assert not bake.run(["-l"])
    assert_in_stderr(capfd, "sky130_fd_sc_hd")


@sky130_required
def test_sky130_impl_populate(bake, project):
    """impl populates its flow dir using a library the PDK manifest registered;
    yosys-openroad is the default flow, so no config.impl.flow is needed."""
    project("sky130")
    assert not bake.run(["counter", "impl", "-p"])
    assert Path("flow/counter/impl").is_dir()


@sky130_required
@openroad_required
def test_sky130_impl_run(bake, capfd, project):
    """Full impl run on sky130: synthesis, floorplan, CTS on the constrained
    clock, routing without violations, a netlist of sky130 cells and an SDF
    per corner."""
    project("sky130")
    assert not bake.run(["counter", "impl"])
    assert_stderr(capfd, expect=["TritonCTS found 1 clock nets", "Number of violations = 0"],
                  expect_not=["WARNING: no clock defined"])
    netlist = Path("work/counter/impl/output/counter.v").read_text()
    assert "sky130_fd_sc_hd__" in netlist
    assert "$_" not in netlist                      # nothing left unmapped
    for corner in ("", "_TT", "_FF", "_SS"):
        assert "IOPATH" in Path(f"work/counter/impl/output/counter{corner}.sdf").read_text()
    assert Path("work/counter/impl/output/counter.def").is_file()


@sky130_required
@openroad_required
@iverilog_required
def test_sky130_impl_vrf(bake, capfd, project):
    """impl-vrf simulates the implemented netlist with the sky130 cell models
    and the SDF from impl annotated; the counter testbench passes."""
    project("sky130")
    assert not bake.run(["counter", "impl-vrf"])
    assert_stderr(capfd, expect=["Test finished."],
                  expect_not=["Expected:",                  # no $error from the testbench
                              "Omitting $sdf_annotate"])    # -gspecify was passed
    assert Path("work/counter/impl-vrf/counter_test/counter.sdf").is_symlink()


@sky130_required
@openroad_required
@iverilog_required
def test_sky130_hierarchical_impl(bake, capfd, project):
    """example/05 as shipped: the adder is implemented on demand, the accumulator
    is implemented with it as a hard macro, and both netlists simulate."""
    os.chdir(project("sky130").parents[2] / "example" / "05_hierarchical")
    assert not bake.run(["accumulator_hard", "impl-vrf"])
    out = stderr(capfd)
    assert "Running impl on block adder (dependency of accumulator_hard)" in out
    assert "Test finished." in out and "Expected:" not in out
    for f in ("adder.lef", "adder_TT.lib", "adder_FF.lib", "adder_SS.lib"):
        assert Path(f"work/adder/impl/output/{f}").is_file()
    assert "- u_adder adder + FIXED" in Path("work/accumulator_hard/impl/output/accumulator.def").read_text()
    assert Path("work/accumulator_hard/impl/output/accumulator.lef").is_file()


# ===========================================================================
# Tests — a block's top parameters and cell (block(parameters=..., cell=...))
# ===========================================================================

def _vars(path):
    return json.loads(Path(path, "bake_vars.json").read_text())


def test_parameters_and_cell_reach_impl(bake, project):
    """A block implementing another's RTL with parameters of its own: the flow
    elaborates the top with them and names the design after the cell."""
    project("parameters")
    assert not bake.run(["lane_wide", "impl"])
    tpl = _vars("work/lane_wide/impl")
    assert tpl["BAKE_TOP"] == "lane" and tpl["BAKE_CELL"] == "lane_wide"
    assert tpl["BAKE_TOP_PARAMETERS"] == {"WIDE": 1}
    assert Path("work/lane_wide/impl/output/lane_wide.v").is_file()
    # A dict is JSON in a .tpl file
    assert Path("work/lane_wide/impl/output/elaborated.txt").read_text() == 'lane {"WIDE": 1}\n'


def test_cell_defaults_to_top(bake, project):
    """Without parameters= or cell=, the cell is the top and no parameter is set."""
    project("parameters")
    assert not bake.run(["lane", "impl"])
    tpl = _vars("work/lane/impl")
    assert tpl["BAKE_CELL"] == "lane" and tpl["BAKE_TOP_PARAMETERS"] == {}
    assert Path("work/lane/impl/output/lane.v").is_file()


def test_parameters_not_inherited(bake, project):
    """A block including a parameterised block as RTL elaborates its own top,
    without the included block's parameters or cell."""
    project("parameters")
    assert not bake.run(["outer", "impl"])
    tpl = _vars("work/outer/impl")
    assert tpl["BAKE_TOP"] == "outer" and tpl["BAKE_CELL"] == "outer" and tpl["BAKE_TOP_PARAMETERS"] == {}


def test_parent_gets_implemented_cells(bake, capfd, project):
    """A design including the block implemented twice gets two netlists, one
    per cell; implemented, the block is its cell, with nothing left to set."""
    project("parameters")
    assert not bake.run(["pair", "vrf"])
    design = next(ln for ln in vrf_run_sh("pair", "pair_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert "work/lane_wide/impl/output/lane_wide.v" in design
    assert "work/lane_narrow/impl/output/lane_narrow.v" in design
    assert _vars("work/lane_narrow/impl")["BAKE_TOP_PARAMETERS"] == {"WIDE": False, "NAME": "narrow"}
    assert not bake.run(["lane_wide", "impl-vrf", "-t", "lane_alone"])
    tpl = _vars("work/lane_wide/impl-vrf/lane_alone")
    assert tpl["BAKE_TOP"] == tpl["BAKE_CELL"] == "lane_wide"
    assert tpl["BAKE_TOP_PARAMETERS"] == {} and tpl["BAKE_SIM_TOP_PARAMETERS"] == {}


def test_two_designs_of_one_cell_refused(bake, capfd, project):
    project("parameters")
    assert bake.run(["clash", "impl"]) == 1
    assert_in_stderr(capfd, "Block 'clash' holds two designs of cell 'lane_wide'")


def test_parameters_change_makes_stale(bake, capfd, project):
    """The parameters and the cell are inputs of the step: changing either
    builds the block again (another cell names other outputs, too)."""
    project("parameters")
    assert not bake.run(["lane_wide", "impl"])
    Path("manifest").write_text(Path("manifest").read_text().replace('{"WIDE": 1}, cell', '{"WIDE": 2}, cell'))
    capfd.readouterr()
    assert not bake.run(["lane_wide", "impl"])
    assert_in_stderr(capfd, "was built with a different configuration (template variables)")
    Path("manifest").write_text(Path("manifest").read_text().replace('cell="lane_wide")', 'cell="lane_wider")'))
    capfd.readouterr()
    assert not bake.run(["lane_wide", "impl"])
    assert_in_stderr(capfd, "Step impl completed")
    assert Path("work/lane_wide/impl/output/lane_wider.v").is_file()


def test_parameters_dry_run_note(bake, capfd, project):
    project("parameters")
    assert not bake.run(["lane_wide", "impl", "-n"])
    assert_in_stderr(capfd, "(top lane(WIDE=1), cell lane_wide)")


def test_sim_top_parameters(bake, project):
    """A simulation gets the block's parameters when its top is the block's
    top, not when a testbench instantiates it."""
    project("parameters")
    assert not bake.run(["lane_wide", "vrf", "-t", "lane_alone"])
    assert not bake.run(["lane_wide", "vrf", "-t", "lane_in_tb"])
    assert _vars("work/lane_wide/vrf/lane_alone")["BAKE_SIM_TOP_PARAMETERS"] == {"WIDE": 1}
    assert _vars("work/lane_wide/vrf/lane_in_tb")["BAKE_SIM_TOP_PARAMETERS"] == {}


def test_parameters_in_source_template(bake, project):
    """A bench's source template reads the parameters as a dict, {} for none."""
    project("parameters")
    for block, columns, wide in (("bench_wide", 18, 1), ("bench_plain", 16, 0)):
        assert not bake.run([block, "vrf"])
        bench = next(Path(f"work/{block}/vrf/_build/src").glob("*/bench_tb.sv")).read_text()
        assert f"localparam int Columns = {columns};" in bench and f"lane #(.WIDE({wide}))" in bench


def test_builtin_vrf_flow_sets_parameters(bake, project, monkeypatch):
    """The built-in vrf flow sets the simulation top's parameters (a fake
    iverilog records its arguments)."""
    path = project("parameters")
    monkeypatch.setenv("PATH", f"{path / 'fake_bin'}:{os.environ['PATH']}")
    assert not bake.run(["bench", "vrf", "-o", "vrf.flow=builtin_vrf_flow"])
    args = Path("work/bench/vrf/bench_test/iverilog.args").read_text().splitlines()
    assert "-Plane_tb.WIDE=1" in args and "-Plane_tb.RATIO=0.5" in args


@iverilog_required
def test_builtin_vrf_flow_parameters_simulate(bake, capfd, project):
    project("parameters")
    assert not bake.run(["bench", "vrf", "-o", "vrf.flow=builtin_vrf_flow"])
    assert_in_stderr(capfd, "WIDE=1 RATIO=0.50")


@pytest.mark.parametrize("simulator, expected", [
    ("icarus", ["-Ptb.N=1", "-Ptb.S=\"a b\""]),
    ("verilator", ["-GN=1", "-GS=\"a b\""]),
])
def test_vrf_parameter_options(simulator, expected):
    """Each simulator's option for a top parameter: a bool as 1, a string as
    a string literal, each option one shell word."""
    run = _vrf_run_script()
    options = run.parameter_options(run.SIMULATOR_OPTIONS[simulator], "tb", {"N": True, "S": "a b"})
    assert [shlex.split(o)[0] for o in options] == expected


@pytest.mark.parametrize("block, message", [
    ('block(name="b", top="t", parameters={"1N": 1})', "'1N' is not a parameter name"),
    ('block(name="b", top="t", parameters={"N": [1]})', "parameter N is [1]; a value is an int"),
    ('block(name="b", top="t", parameters=[1])', "parameters= takes a dict"),
    ('block(name="b", parameters={"N": 1})', "Block 'b': parameters needs top="),
    ('block(name="b", cell="c")', "Block 'b': cell needs top="),
    ('block(name="b", top="t", cell="a/b")', "'a/b' cannot name a design"),
])
def test_parameters_validated(bake, capfd, project, block, message):
    project("parameters")
    Path("manifest").write_text(Path("manifest").read_text() + block + "\n")
    assert bake.run() == 1
    assert_in_stderr(capfd, message)


def test_release_records_cell_and_parameters(bake, project, tmp_path):
    """A release of the block records its cell, which a design instantiates,
    and the parameters it was elaborated with; a design using the release
    gets the cell."""
    project("parameters")
    root = tmp_path / "published"
    assert not bake.run(["lane_wide", "impl-publish", "-o", f"publish.root={root}", "-o", "publish.name=p1"])
    where = root / "lanes" / "lane_wide" / "p1"
    rel = json.loads((where / "release.json").read_text())
    assert rel["top"] == rel["cell"] == "lane_wide" and rel["parameters"] == {"WIDE": 1}
    assert rel["data"]["netlist_files"] == ["netlist/lane_wide.v"]
    Path("manifest").write_text(Path("manifest").read_text().replace(
        'includes={"lane_wide": "impl", "lane_narrow": "impl"}',
        'includes={"lane_wide": "release", "lane_narrow": "impl"}'))
    assert not bake.run(["pair", "vrf", "-o", f"release.path={root}", "-o", "release.use.lane_wide=p1"])
    design = next(ln for ln in vrf_run_sh("pair", "pair_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert f"{where}/netlist/lane_wide.v" in design
    _writable(tmp_path)


# ===========================================================================
# Tests — releases (config.release, the release recipe, external())
# ===========================================================================

def _impl_vars(block):
    return json.loads(Path(f"work/{block}/impl/bake_vars.json").read_text())


def test_release_include_falls_back_to_recipe(bake, capfd, project):
    """Without a selection, a release include builds the block with the
    fallback recipe, in the work directory of that recipe."""
    project("release")
    assert not bake.run(["top", "vrf"])
    out = stderr(capfd)
    assert "Block sub: no release selected (config.release.use), building it with impl" in out
    assert "Running impl on block sub (dependency of top)" in out
    design = next(ln for ln in vrf_run_sh("top", "top_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert "work/sub/impl/output/block.v" in design


def test_release_include_uses_selected_release(bake, capfd, project):
    """With a selection, nothing of the block is built: the parent gets the
    release's files."""
    project("release")
    assert not bake.run(["top", "impl", "-o", "release.use.sub=v1"])
    out = stderr(capfd)
    assert "Block sub: release v1 (hand-written for the tests)" in out
    assert "Failing checks: drc" in out
    assert not Path("work/sub").exists()
    tpl = _impl_vars("top")
    assert tpl["BAKE_MACRO_NETLIST_FILES"][0].endswith("releases/demo/sub/v1/netlist/block.v")
    assert tpl["BAKE_MACRO_PHYSICAL"][0].endswith("releases/demo/sub/v1/lef/block.lef")
    assert tpl["BAKE_MACRO_LIBERTY_FILES_TC"][0].endswith("releases/demo/sub/v1/liberty/TC/block.lib")


def test_release_selected_in_manifest(bake, project):
    project("release")
    Path("manifest").write_text(Path("manifest").read_text() + 'config.release.use = {"sub": "v1"}\n')
    assert not bake.run(["top", "vrf"])
    design = next(ln for ln in vrf_run_sh("top", "top_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert "releases/demo/sub/v1/netlist/block.v" in design
    sim = json.loads(Path("work/top/vrf/top_test/bake_vars.json").read_text())
    assert "NETLIST" in sim["BAKE_SIM_DEFINES"]   # the release's simulation defines


def test_release_dry_run_names_version(bake, capfd, project):
    project("release")
    assert not bake.run(["top", "impl", "-n", "-o", "release.use.sub=v1"])
    assert_in_stderr(capfd, "sub release (release v1)  (dependency of top)")


def test_release_recipe_run_directly(bake, capfd, project):
    """bake <block> release reports the selected release and builds nothing;
    without a selection it builds the block with the fallback recipe."""
    project("release")
    assert not bake.run(["sub", "release", "-o", "release.use.sub=v1"])
    assert_in_stderr(capfd, "Block sub: release v1")
    assert not Path("work/sub").exists()
    assert not bake.run(["sub", "release"])
    assert Path("work/sub/impl/output/block.v").is_file()


def test_release_fallback_per_block(bake, capfd, project):
    """A block's release_recipe replaces config.release.recipe."""
    project("release")
    assert not bake.run(["sub_syn", "release"])
    assert_in_stderr(capfd, "Block sub_syn: no release selected (config.release.use), building it with dummy")


def test_release_followed_by_steps(bake, project):
    """release-<step>: the steps after a release run on its data, in the
    block's own work directory, never in the release."""
    project("release")
    assert not bake.run(["top_chain", "impl", "-o", "release.use.sub=v1"])
    assert Path("work/sub/release-dummy").is_dir()
    assert not Path("releases/demo/sub/v1/work").exists()
    assert _impl_vars("top_chain")["BAKE_MACRO_PHYSICAL"][0].endswith("releases/demo/sub/v1/lef/block.lef")


@pytest.mark.parametrize("args, message", [
    (["-o", "release.use.sub=v9"],
     "Block 'sub': no release v9 under "),
    (["-o", "release.use.sub=v9"],
     "Its releases: v1, v16, vlib."),
    (["-o", "release.use.sub=v16"],
     "Release sub@v16 was built with other project options: width=16 (this run: 8)."),
    (["-o", "release.use.sub=vlib"],
     "Release sub@vlib is mapped to library 'nolib', which is not declared"),
])
def test_release_selection_errors(bake, capfd, project, args, message):
    project("release")
    assert bake.run(["top", "impl"] + args) == 1
    assert message in stderr(capfd)


def test_release_without_roots(bake, capfd, project):
    project("release")
    Path("manifest").write_text(Path("manifest").read_text() + "config.release.path = []\n")
    assert bake.run(["top", "impl", "-o", "release.use.sub=v1"]) == 1
    assert_in_stderr(capfd, "config.release.path names no release root to find it in")


def test_release_project_option_matches(bake, project):
    """A release built with width=16 is used by a run with width=16."""
    project("release")
    assert not bake.run(["top", "impl", "-o", "width=16", "-o", "release.use.sub=v16"])


def test_release_only_first(bake, capfd, project):
    project("release")
    assert bake.run(["sub", "dummy-release"]) == 1
    assert_in_stderr(capfd, "release can only be the first step of a recipe")


def test_external_block_needs_selection(bake, capfd, project):
    project("release")
    assert bake.run(["top_ana", "impl"]) == 1
    assert_in_stderr(capfd, "is external: select one of its releases with "
                            "config.release.use[\"ana\"] (or -o release.use.ana=<version>)")
    assert not bake.run(["top_ana", "impl", "-o", "release.use.ana=a1"])
    assert _impl_vars("top_ana")["BAKE_MACRO_PHYSICAL"][0].endswith("releases/demo/ana/a1/lef/ana.lef")


def test_external_block_only_from_releases(bake, capfd, project):
    project("release")
    assert bake.run(["ana", "vrf"]) == 1
    assert_in_stderr(capfd, "is external: it only exists as releases, so it takes recipes that start "
                            "with release")
    bad = 'block(name="bad", top="top", includes={"ana": "impl"}, rtl_files=["../rtl/top.v"])\n'
    Path("manifest").write_text(Path("manifest").read_text() + bad)
    assert bake.run([]) == 1
    assert_in_stderr(capfd, "is external and only exists as releases")


def test_external_block_includes_nothing(bake, capfd, project):
    project("release")
    Path("manifest").write_text(Path("manifest").read_text() + 'external(name="x", top="x", includes=["sub"])\n')
    assert bake.run([]) == 1
    assert_in_stderr(capfd, "an external block includes nothing")


def test_release_listing(bake, capfd, project):
    """The listing elaborates release includes like any other."""
    project("release")
    assert not bake.run(["-o", "release.use.sub=v1"])
    assert_in_stderr(capfd, "- top  (needs sub release: release v1)")
    assert not bake.run([])
    assert_in_stderr(capfd, "- top  (needs sub release: no release selected, not built)")


# ===========================================================================
# Tests — publishing releases (the publish step)
# ===========================================================================

def _publish(bake, root, *more):
    return bake.run(["sub", "impl-publish", "-o", f"publish.root={root}", *more])


def test_publish_then_use(bake, capfd, project, tmp_path):
    """impl-publish saves the implemented block as a read-only release that
    records where it comes from; a parent then uses it without building."""
    project("release")
    root = tmp_path / "published"
    assert not _publish(bake, root, "-o", "publish.name=p1", "-o", "publish.label=first")
    where = root / "demo" / "sub" / "p1"
    rel = json.loads((where / "release.json").read_text())
    assert rel["recipe"] == "impl" and rel["label"] == "first"
    assert rel["project"] == {"name": "demo", "options": {"width": 8}}
    assert rel["data"]["netlist_files"] == ["netlist/block.v"]
    assert rel["checks"]["integrity"]["status"] == "pass"
    assert rel["producer"]["kind"] == "publish"
    assert "rtl/sub.v" in rel["sources"]["files"]
    assert not os.access(where / "netlist" / "block.v", os.W_OK)
    published = json.loads(Path("work/sub/impl-publish/output/published.json").read_text())
    assert published["version"] == "p1"

    shutil.rmtree("work/sub")
    assert not bake.run(["top", "vrf", "-o", f"release.path={root}", "-o", "release.use.sub=p1"])
    assert not Path("work/sub").exists()
    design = next(ln for ln in vrf_run_sh("top", "top_test").splitlines() if ln.startswith("echo 'DESIGN="))
    assert f"{where}/netlist/block.v" in design
    for path in [where, *where.rglob("*")]:
        path.chmod(path.stat().st_mode | 0o200)


def test_publish_flow_adds_to_release(bake, project, tmp_path):
    """A project's publish flow adds what it leaves in output/: the results
    of its checks, the layout, the LVS netlist, reports."""
    project("release")
    flow = Path("checking_publish")
    flow.mkdir()
    (flow / "run.sh").write_text(
        "#!/bin/sh\nset -e\nmkdir -p output/stream output/lvs output/reports\n"
        "echo gds > output/stream/block.gds\necho '.SUBCKT block' > output/lvs/block.cdl\n"
        "echo 'DRC: 0' > output/reports/drc.rpt\n"
        "echo '{\"drc\": {\"status\": \"pass\", \"value\": 0, \"report\": \"reports/drc.rpt\"}}' "
        "> output/checks.json\n")
    (flow / "run.sh").chmod(0o755)
    Path("manifest").write_text(Path("manifest").read_text()
                                + 'from bake import flow\n'
                                + 'flow(name="checking_publish", run_cmd="run.sh", dir="checking_publish")\n'
                                + 'config.publish.flow = "checking_publish"\n')
    assert not _publish(bake, tmp_path, "-o", "publish.name=p1")
    where = tmp_path / "demo" / "sub" / "p1"
    rel = json.loads((where / "release.json").read_text())
    assert rel["data"]["stream_files"] == ["stream/block.gds"] and rel["data"]["lvs_files"] == ["lvs/block.cdl"]
    assert rel["checks"]["quality"] == {"drc": {"status": "pass", "value": 0, "report": "reports/drc.rpt"}}
    assert (where / "reports" / "drc.rpt").is_file()
    _writable(tmp_path)


def test_publish_never_overwrites(bake, capfd, project, tmp_path):
    project("release")
    assert not _publish(bake, tmp_path, "-o", "publish.name=p1")
    assert _publish(bake, tmp_path, "-o", "publish.name=p1", "-f") == 1
    assert_in_stderr(capfd, "Release sub@p1 exists")
    for path in [tmp_path / "demo", *(tmp_path / "demo").rglob("*")]:
        path.chmod(path.stat().st_mode | 0o200)


def test_publish_default_version(bake, project, tmp_path):
    """Outside git, the version is the date and time."""
    project("release")
    assert not _publish(bake, tmp_path)
    (version,) = [p.name for p in (tmp_path / "demo" / "sub").iterdir()]
    assert re.match(r"^\d{8}-\d{6}$", version)
    for path in [tmp_path / "demo", *(tmp_path / "demo").rglob("*")]:
        path.chmod(path.stat().st_mode | 0o200)


def test_publish_needs_root(bake, capfd, project):
    project("release")
    assert bake.run(["sub", "impl-publish"]) == 1
    assert_in_stderr(capfd, "config.publish.root is not set: nowhere to publish")


def test_publish_takes_built_blocks(bake, capfd, project, tmp_path):
    project("release")
    assert bake.run(["sub", "release-publish", "-o", f"publish.root={tmp_path}",
                     "-o", "release.use.sub=v1"]) == 1
    assert_in_stderr(capfd, "publish saves a block a recipe built")


ADC_INI = """\
[block]
name = adc
top = block
placeholders = liberty.SS   ; not characterised yet

[views]
netlist = export/adc.v
lef = export/adc.lef
stream = export/adc.gds
lvs = export/adc.cdl

[liberty]
TT = export/adc_tt.lib
SS = export/adc_tt.lib

[provenance]
library = ADC_LIB
"""


def _analog(ini=ADC_INI, **changes):
    """adc's hand-over in analog/: its source file and its files."""
    export = Path("analog/export")
    export.mkdir(parents=True, exist_ok=True)
    files = {"adc.v": "module block(); endmodule\n", "adc.lef": "MACRO block\n", "adc_tt.lib": "library(adc) {}\n",
             "adc.gds": "gds", "adc.cdl": ".SUBCKT block\n", **changes}
    for name, text in files.items():
        (export / name).write_text(text)
    Path("analog/adc.ini").write_text(ini)


def _writable(root):
    for path in [root, *Path(root).rglob("*")]:
        path.chmod(path.stat().st_mode | 0o200)


# A flow that also writes a library directory, output/block_lib/, and hands
# it on beside the block's layout when its option "library" is on.
LIBRARY_FLOW = '''
from bake import flow

def _with_library(step, data):
    if step.flow_options["library"]:
        lib = str(step.outputdir / "block_lib")
        data.layout_info = " ".join(filter(None, [data.layout_info, lib]))
    return data

flow(name="library_impl", corners=[("TC", "Typical Case")], run_cmd="run.sh", dir="library_impl",
     tpl_defaults={"library": False}, output_data=_with_library)
config.impl.flow = "library_impl"
'''


def _library_flow(writes_library=True, manifest=LIBRARY_FLOW):
    flow = Path("library_impl")
    flow.mkdir()
    script = "#!/bin/sh\nset -e\nmkdir -p output\ntouch output/block.v output/block.sdf\n"
    if writes_library:
        script += "mkdir -p output/block_lib/cell\necho layout > output/block_lib/cell/layout.db\n"
    (flow / "run.sh").write_text(script)
    (flow / "run.sh").chmod(0o755)
    Path("manifest").write_text(Path("manifest").read_text() + manifest)


def test_flow_extends_output_data(bake, project, tmp_path):
    """A flow's output_data hook adds to what its step hands on, here by a
    flow option: the library directory reaches the release whole."""
    project("release")
    _library_flow()
    assert not _publish(bake, tmp_path, "-o", "publish.name=p1")
    rel = json.loads((tmp_path / "demo" / "sub" / "p1" / "release.json").read_text())
    assert not rel["data"].get("layout_info")

    Path("manifest").write_text(Path("manifest").read_text() + 'config.impl.flow_options = {"library": True}\n')
    assert not _publish(bake, tmp_path, "-o", "publish.name=p2")
    where = tmp_path / "demo" / "sub" / "p2"
    rel = json.loads((where / "release.json").read_text())
    assert rel["data"]["layout_info"] == "lef/block_lib"
    assert (where / "lef" / "block_lib" / "cell" / "layout.db").read_text() == "layout\n"
    _writable(tmp_path)


def test_flow_output_data_is_an_output(bake, capfd, project):
    """What the hook hands on from the output directory is an output of the
    step: a run that does not leave it fails, and one where it went missing
    runs again."""
    project("release")
    _library_flow(writes_library=False, manifest=LIBRARY_FLOW + 'config.impl.flow_options = {"library": True}\n')
    assert bake.run(["sub", "impl"]) == 1
    assert_in_stderr(capfd, "/sub/impl/output/block_lib")

    Path("library_impl/run.sh").write_text(
        "#!/bin/sh\nset -e\nmkdir -p output/block_lib\ntouch output/block.v output/block.sdf\n")
    assert not bake.run(["sub", "impl"])
    shutil.rmtree("work/sub/impl/output/block_lib")
    assert not bake.run(["sub", "impl"])
    assert Path("work/sub/impl/output/block_lib").is_dir()


def test_flow_output_data_returns_data(bake, capfd, project):
    project("release")
    _library_flow(manifest=LIBRARY_FLOW.replace("    return data\n", "    pass\n"))
    assert bake.run(["sub", "impl"]) == 1
    assert_in_stderr(capfd, "its output_data returned nothing")


def test_publish_external(bake, capfd, project, tmp_path):
    """bake adc publish makes a release of the files an external block's
    source file names, for the project's options; a parent then uses it."""
    project("release")
    _analog()
    assert not bake.run(["adc", "publish", "-o", f"publish.root={tmp_path}", "-o", "publish.name=a1"])
    where = tmp_path / "demo" / "adc" / "a1"
    rel = json.loads((where / "release.json").read_text())
    assert rel["top"] == "block" and rel["project"] == {"name": "demo", "options": {"width": 8}}
    assert rel["data"]["liberty_files"] == {"TT": ["liberty/TT/adc_tt.lib"], "SS": ["liberty/SS/adc_tt.lib"]}
    assert rel["data"]["stream_files"] == ["stream/adc.gds"] and rel["data"]["lvs_files"] == ["lvs/adc.cdl"]
    assert rel["placeholders"] == ["liberty.SS"]
    assert rel["producer"]["kind"] == "external" and rel["producer"]["notes"] == {"library": "ADC_LIB"}
    assert rel["producer"]["source"] == str(Path("analog/adc.ini").absolute())
    assert rel["sources"]["root"] == "external" and len(rel["sources"]["files"]) == 5
    assert (where / "reports" / "adc.ini").read_text() == ADC_INI
    assert not os.access(where / "lef" / "adc.lef", os.W_OK)

    assert not bake.run(["top_adc", "vrf", "-o", f"release.path={tmp_path}", "-o", "release.use.adc=a1"])
    _writable(tmp_path)


def test_publish_external_default_version(bake, project, tmp_path):
    """A hand-over's version is its date, and its date and time when one was
    published that day; files that did not change are not published again."""
    project("release")
    _analog()
    args = ["adc", "publish", "-o", f"publish.root={tmp_path}"]
    assert not bake.run(args)
    today = datetime.date.today().strftime("%Y%m%d")
    assert [p.name for p in (tmp_path / "demo" / "adc").iterdir()] == [today]
    assert not bake.run(args)
    assert len(list((tmp_path / "demo" / "adc").iterdir())) == 1
    _analog(**{"adc.lef": "MACRO block\n  SIZE 1 BY 1 ;\n"})
    assert not bake.run(args)
    versions = sorted(p.name for p in (tmp_path / "demo" / "adc").iterdir())
    assert len(versions) == 2 and versions[0] == today and versions[1].startswith(today + "-")
    _writable(tmp_path)


@pytest.mark.parametrize("ini, more, message", [
    (ADC_INI.replace("[views]", "[view]"), [], "unknown section [view] (did you mean"),
    (ADC_INI.replace("lef =", "leff ="), [], "unknown key leff in [views] (did you mean"),
    (ADC_INI.replace("export/adc.lef", "export/gone.lef"), [],
     "[views] lef: "),
    (ADC_INI.replace("name = adc", "name = dac"), [], "describes block"),
    (ADC_INI.replace("top = block", "top = adc_top"), [], "top adc_top, but external()"),
    (ADC_INI.replace("top = block\n", ""), [], "[block] needs top"),
    (ADC_INI + "[sdf]\nTT = a.sdf b.sdf\n", [], "[sdf] TT: give one file per corner"),
    (ADC_INI, ["-o", "publish.source=elsewhere.ini"], "elsewhere.ini: [Errno 2]"),
])
def test_publish_external_refuses(bake, capfd, project, tmp_path, ini, more, message):
    project("release")
    _analog(ini)
    assert bake.run(["adc", "publish", "-o", f"publish.root={tmp_path}", *more]) == 1
    assert_in_stderr(capfd, message)
    assert not (tmp_path / "demo").exists()


def test_publish_external_needs_source(bake, capfd, project, tmp_path):
    project("release")
    assert bake.run(["ana", "publish", "-o", f"publish.root={tmp_path}"]) == 1
    assert_in_stderr(capfd, "is external and has no source file to publish from")
    assert bake.run(["ana", "impl"]) == 1
    assert_in_stderr(capfd, "and publish, which makes a release from its source file")


# ===========================================================================
# Tests — variants (variant())
# ===========================================================================

def test_variant_uses_its_releases(bake, capfd, project):
    """A variant builds its base with its own releases, in a work directory
    of its own, while the base keeps building its includes."""
    project("release")
    assert not bake.run(["top@r1", "impl"])
    assert not Path("work/sub").exists()
    tpl = _impl_vars("top@r1")
    assert tpl["BAKE_MACRO_PHYSICAL"][0].endswith("releases/demo/sub/v1/lef/block.lef")
    assert tpl["BAKE_BLOCK"] == "top" and tpl["BAKE_VARIANT"] == "r1"
    assert tpl["BAKE_DESIGN_VERILOG_FILES"][0].endswith("rtl/top.v")
    assert not bake.run(["top", "vrf"])        # the base: no selection, sub is built
    assert Path("work/sub/impl").is_dir()
    assert Path("work/top@r1/impl").is_dir() and Path("work/top/vrf").is_dir()


def test_variant_release_wins_over_config(bake, project):
    project("release")
    # v16 was built with width=16: selected, it would be refused
    assert not bake.run(["top@r1", "impl", "-o", "release.use.sub=v16"])
    assert _impl_vars("top@r1")["BAKE_MACRO_PHYSICAL"][0].endswith("sub/v1/lef/block.lef")


def test_variant_runs_base_tests_and_flow_copy(bake, capfd, project):
    """A variant runs its base's tests, and the base's copy of a flow."""
    project("release")
    assert not bake.run(["top", "impl", "-p", "-o", "release.use.sub=v1"])
    assert Path("flow/top/impl").is_dir()
    capfd.readouterr()
    assert not bake.run(["top@r1", "impl"])
    assert_in_stderr(capfd, "Flow: the block's copy in")
    assert not bake.run(["top@r1", "vrf", "-t", "top_test"])
    assert Path("work/top@r1/vrf/top_test/run.sh").is_file()
    assert not bake.run([])
    assert_in_stderr(capfd, "- top@r1  (needs sub release: release v1)")


def test_variant_of_unknown_block(bake, capfd, project):
    project("release")
    Path("manifest").write_text(Path("manifest").read_text() + 'variant("ghost", "x")\n')
    assert bake.run([]) == 1
    assert_in_stderr(capfd, "Variant 'ghost@x' copies block 'ghost', which is not declared")


def test_variant_of_external_refused(bake, capfd, project):
    project("release")
    Path("manifest").write_text(Path("manifest").read_text() + 'variant("ana", "x")\n')
    assert bake.run([]) == 1
    assert_in_stderr(capfd, "a variant copies a block that is built")


# ===========================================================================
# Tests — --update-flow: bring a flow copy up to date with its flow
# ===========================================================================

UPDATE_FILES = {
    "run.sh.tpl": "#!/bin/bash\necho a\necho b\necho c\necho d\necho e\n",
    "same.txt": "same\n",
    "both.txt": "1\n2\n3\n4\n5\n6\n7\n8\n",
    "copy_only.txt": "c1\n",
    "flow_only.txt": "f1\n",
    "gone_clean.txt": "g\n",
    "gone_edited.txt": "g\n",
    "clash.txt": "x\n2\n3\n",
}


def _git_in(cwd, *args):
    import subprocess
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def flow_copy(bake, project, tmp_run_dir):
    """The sample project with its vrf flow committed in a git repository (with
    extra files) and populated into the block's copy. Returns (flow, copy)."""
    if shutil.which("git") is None:
        pytest.skip("git not available")
    project("sample")
    flow = Path("../flows/vrf").resolve()
    for name, text in UPDATE_FILES.items():
        (flow / name).write_text(text)
    _git_in(tmp_run_dir, "init", "-q")
    _git_in(tmp_run_dir, "add", "test/projects/flows")
    _git_in(tmp_run_dir, "commit", "-qm", "flows")
    assert not bake.run(["sample_target", "vrf", "-p"])
    return flow, Path("flow/sample_target/vrf/sample_test")


def _change_flow(flow, tmp_run_dir, **edits):
    for name, text in edits.items():
        path = flow / name.replace("__", ".")
        if text is None:
            path.unlink()
        else:
            path.write_text(text)
    _git_in(tmp_run_dir, "add", "test/projects/flows")
    _git_in(tmp_run_dir, "commit", "-qm", "flows change", "--allow-empty")


def test_update_flow_each_case(bake, capfd, flow_copy, tmp_run_dir):
    """Every row of the table: replace, keep, merge, own file, remove, report, add."""
    flow, copy = flow_copy
    # copy edits
    (copy / "run.sh.tpl").write_text(UPDATE_FILES["run.sh.tpl"].replace("echo a", "echo A"))
    (copy / "both.txt").write_text("one\n2\n3\n4\n5\n6\n7\n8\n")
    (copy / "copy_only.txt").write_text("mine\n")
    (copy / "own.txt").write_text("own\n")
    (copy / "gone_edited.txt").write_text("edited\n")
    # flow edits
    _change_flow(flow, tmp_run_dir, **{
        "run__sh__tpl": UPDATE_FILES["run.sh.tpl"].replace("echo e", "echo E"),
        "both__txt": "1\n2\n3\n4\n5\n6\n7\neight\n",
        "same__txt": "same, changed\n",
        "flow_only__txt": "f1\nf2\n",
        "gone_clean__txt": None, "gone_edited__txt": None,
        "added__txt": "new\n",
    })
    capfd.readouterr()
    assert not bake.run(["sample_target", "vrf", "--update-flow"])
    err = stderr(capfd)
    assert (copy / "run.sh.tpl").read_text() == "#!/bin/bash\necho A\necho b\necho c\necho d\necho E\n"  # merged
    assert (copy / "both.txt").read_text() == "one\n2\n3\n4\n5\n6\n7\neight\n"                          # merged
    assert (copy / "same.txt").read_text() == "same, changed\n"                                         # replaced
    assert (copy / "flow_only.txt").read_text() == "f1\nf2\n"                                           # replaced
    assert (copy / "copy_only.txt").read_text() == "mine\n"                                             # kept
    assert (copy / "own.txt").read_text() == "own\n"                                                    # not in base
    assert not (copy / "gone_clean.txt").exists()                                                       # removed
    assert (copy / "gone_edited.txt").read_text() == "edited\n"                                         # kept, reported
    assert (copy / "added.txt").read_text() == "new\n"                                                  # added
    assert "2 merged" in err and "2 replaced" in err and "1 added" in err and "1 removed" in err
    assert "gone_edited.txt" in err and "0 conflicts" in err
    # The new base is recorded: the run no longer warns, and a second update changes nothing.
    record = json.loads((copy / ".bake_flow.json").read_text())
    assert record["git"]["commit"] == _git_in(tmp_run_dir, "rev-parse", "HEAD")
    assert not bake.run(["sample_target", "vrf"])
    assert_not_in_stderr(capfd, "has changed since")
    assert not bake.run(["sample_target", "vrf", "--update-flow"])
    err = stderr(capfd)
    assert "0 replaced" in err and "0 merged" in err and "0 conflicts" in err and "0 added" in err


def test_update_flow_conflict(bake, capfd, flow_copy, tmp_run_dir):
    """Both sides change the same line: markers in the copy, a non-zero exit, and
    the other files still updated."""
    flow, copy = flow_copy
    (copy / "clash.txt").write_text("copy\n2\n3\n")
    _change_flow(flow, tmp_run_dir, clash__txt="flow\n2\n3\n", same__txt="s2\n")
    capfd.readouterr()
    assert bake.run(["sample_target", "vrf", "--update-flow"]) == 1
    text = (copy / "clash.txt").read_text()
    assert "<<<<<<<" in text and "copy\n" in text and "flow\n" in text
    assert (copy / "same.txt").read_text() == "s2\n"
    assert_stderr(capfd, expect=["1 conflicts", "clash.txt", "resolve the conflict markers", "-p` to record it"])
    # The record is held back: the flow still counts as changed, until -p records the resolved copy.
    recorded = json.loads((copy / ".bake_flow.json").read_text())["git"]["commit"]
    assert recorded != _git_in(tmp_run_dir, "rev-parse", "HEAD")
    assert not bake.run(["sample_target", "vrf"])
    assert_in_stderr(capfd, "has changed since")
    (copy / "clash.txt").write_text("resolved\n2\n3\n")
    assert not bake.run(["sample_target", "vrf", "-p"])
    assert not bake.run(["sample_target", "vrf"])
    assert_not_in_stderr(capfd, "has changed since")


def test_update_flow_binary_file_is_a_conflict(bake, capfd, flow_copy, tmp_run_dir):
    """A binary file changed on both sides cannot be merged: it is left as it is, reported."""
    flow, copy = flow_copy
    (flow / "blob.bin").write_bytes(b"\0\1\2")
    _change_flow(flow, tmp_run_dir)
    assert not bake.run(["sample_target", "vrf", "--update-flow"])        # added
    (copy / "blob.bin").write_bytes(b"\0\1\2\3")
    (flow / "blob.bin").write_bytes(b"\0\1\2\4")
    _change_flow(flow, tmp_run_dir)
    assert bake.run(["sample_target", "vrf", "--update-flow"]) == 1
    assert (copy / "blob.bin").read_bytes() == b"\0\1\2\3"


def test_update_flow_refusals(bake, capfd, project, flow_copy, tmp_run_dir):
    """No copy, no record, a flow outside git, a dirty base, a base missing from
    the repository: each is refused, saying why, and changes nothing."""
    flow, copy = flow_copy
    record_path = copy / ".bake_flow.json"
    good = record_path.read_text()
    _change_flow(flow, tmp_run_dir, same__txt="s2\n")

    def refused(text):
        capfd.readouterr()
        assert bake.run(["sample_target", "vrf", "--update-flow"]) == 1
        assert_in_stderr(capfd, text)
        if copy.is_dir():
            assert (copy / "same.txt").read_text() == "same\n"

    record = json.loads(good)
    record["git"]["dirty"] = True
    record_path.write_text(json.dumps(record))
    refused("uncommitted changes")
    record["git"] = None
    record_path.write_text(json.dumps(record))
    refused("outside a git repository")
    record["git"] = {"path": "x", "commit": "0" * 40, "dirty": False}
    record_path.write_text(json.dumps(record))
    refused("is not in the repository")
    record_path.unlink()
    refused("no populate record")
    shutil.rmtree(copy)
    refused("There is no copy")


def test_update_flow_excludes_other_modes(bake, capfd, project):
    """--update-flow only merges: combined with -n, -i, -f, -c, -r or -p it is a usage error."""
    project("sample")
    for flag in ("-n", "-i", "-f", "-c", "-r", "-p"):
        assert bake.run(["sample_target", "vrf", "--update-flow", flag]) == 2
