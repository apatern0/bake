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

"""Step base class, shared utilities, and recipe orchestration.

Any Step subclass with a `name` registers itself in context.steps when its
class body is executed, so a step is defined by manifest code: the built-in
ones live in `bake/builtin/<name>/manifest`, a project's own in any manifest
it load()s (or in the project manifest itself).

A recipe string such as "tmr-impl-vrf" is split on "-" into the ordered list
of step names ["tmr", "impl", "vrf"].  Recipe.elaborate() instantiates the
steps, threads a StepData through them, and records the dependency recipes
that the block's recipe-form includes require.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import hashlib
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import string
import subprocess
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Optional, TypeVar, TYPE_CHECKING

import jinja2

from . import exceptions, procs
from .context import context

if TYPE_CHECKING:
    from .manifest import BlockSpec, DesignSpec, EnvSpec, MacroSpec


_ENV_PYTHON = re.compile(rb"#!\s*/usr/bin/env\s+python[0-9.]*")


def _looks_up_python(script: Path) -> bool:
    """Whether a Python script leaves its interpreter to PATH: it has no
    shebang, or a #!/usr/bin/env python3 one (python, python3.12, ...)."""
    with open(script, "rb") as handle:
        first = handle.readline().strip()
    return not first.startswith(b"#!") or bool(_ENV_PYTHON.fullmatch(first))


def _fmt_elapsed(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def bake_version() -> str:
    try:
        return importlib.metadata.version("bake-eda")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


# What `-p` writes into a populated copy of a flow: which flow it was copied
# from, the digest of that flow's files then, and the git commit they were at.
FLOW_RECORD = ".bake_flow.json"


def tree_digest(root) -> str:
    """sha256 over the relative path and contents of every file under root,
    the populate record excluded: equal for a flow and an untouched copy."""
    root = Path(root)
    digest = hashlib.sha256()
    for current_dir, subdirs, files in os.walk(root):
        subdirs.sort()
        for name in sorted(files):
            path = Path(current_dir) / name
            if name == FLOW_RECORD and path.parent == root:
                continue
            digest.update(str(path.relative_to(root)).encode("utf-8"))
            digest.update(b"\0")
            with open(path, "rb") as f:
                digest.update(f.read())
            digest.update(b"\0")
    return digest.hexdigest()


def _git(cwd, *args) -> Optional[str]:
    """The output of a git command run in cwd, or None when it fails (no git,
    not a repository)."""
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return proc.stdout.strip()


def _git_bytes(cwd, *args) -> Optional[bytes]:
    """The raw output of a git command run in cwd, or None when it fails."""
    try:
        proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return proc.stdout


def _tree_files(root: Path) -> dict:
    """The files under root, as {path relative to root: absolute path}; the
    populate record and bytecode caches are left out."""
    files = {}
    for current_dir, subdirs, names in os.walk(root):
        subdirs[:] = sorted(d for d in subdirs if d != "__pycache__")
        for name in sorted(names):
            path = Path(current_dir) / name
            rel = path.relative_to(root)
            if str(rel) != FLOW_RECORD:
                files[str(rel)] = path
    return files


def git_state(directory) -> Optional[dict]:
    """The commit a directory is at, its path in its repository and whether
    it has uncommitted changes; None outside a git repository (a flow
    installed with pip, say)."""
    top = _git(directory, "rev-parse", "--show-toplevel")
    commit = _git(directory, "rev-parse", "HEAD") if top else None
    if not top or not commit:
        return None
    status = _git(directory, "status", "--porcelain", "--", ".")
    return {
        "repo":   top,
        "path":   os.path.relpath(Path(directory).resolve(), Path(top).resolve()),
        "commit": commit,
        "dirty":  bool(status),
    }


class BakeTemplate(string.Template):
    """string.Template that only knows $BAKE_* placeholders.

    Any other `$` — Tcl and shell variables, `${x}`, `$1` — is left as it
    is, so flow scripts need no `$$` escaping (which still works: `$$`
    becomes `$`). An unknown $BAKE_ name is still an error.
    """
    flags = re.RegexFlag(0)  # the default IGNORECASE would take $bake_x for a placeholder
    # A str here; Template's metaclass compiles it. `invalid` never matches:
    # a `$` that is not a placeholder is not an error, it is text.
    pattern = r"\$(?:(?P<escaped>\$)|(?P<named>BAKE_[A-Z0-9_]+)|\{(?P<braced>BAKE_[A-Z0-9_]+)\}|(?P<invalid>(?!)))"  # type: ignore[assignment]  # noqa: E501


SOURCE_TEMPLATE_SUFFIX = ".tpl"


def source_name(path) -> str:
    """The name a source file has for the tools: its basename, without the
    template suffix when it is a source template (`tb.sv.tpl` is `tb.sv`)."""
    name = os.path.basename(str(path))
    return name[:-len(SOURCE_TEMPLATE_SUFFIX)] if name.endswith(SOURCE_TEMPLATE_SUFFIX) else name


def _source_environment(directory: Path) -> jinja2.Environment:
    """The Jinja environment of a source template.

    The delimiters are chosen for HDL sources: `{{ }}` is a SystemVerilog
    replication, so an expression is `${ }` (as in a flow's `${BAKE_TOP}`),
    and a statement is a line starting with `//%`, a comment for an editor
    that reads the template as the source it will become. `{% %}` and
    `{# #}` keep their meaning. An undefined variable is an error, as in a
    flow template.
    """
    return jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(directory)),
        undefined=jinja2.StrictUndefined,
        variable_start_string="${",
        variable_end_string="}",
        line_statement_prefix="//%",
        line_comment_prefix="//#",
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
        autoescape=False,
        extensions=["jinja2.ext.do", "jinja2.ext.loopcontrols"],
    )


def _template_error_line(err: BaseException, template: Path) -> Optional[int]:
    """The line of `template` an error comes from, when Jinja knows it."""
    lineno = getattr(err, "lineno", None)
    if lineno and getattr(err, "filename", None) in (None, str(template)):
        return lineno
    tb, line = err.__traceback__, None
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == str(template):
            line = tb.tb_lineno
        tb = tb.tb_next
    return line


def render_source(template, variables: dict, dest_root) -> Path:
    """Render the source template `template` with `variables` and return the
    rendered file, `<dest_root>/<digest of its text>/<name without .tpl>`.

    The directory is named after the text, so the same text is the same
    file, written once: tests that render a template alike share it (and a
    simulation build made from it), tests that render it differently do not
    overwrite each other's.
    """
    template = Path(template)
    try:
        text = _source_environment(template.parent).get_template(template.name).render(variables)
    except jinja2.TemplateNotFound as err:
        raise exceptions.BakeFileError(f"{template}: template '{err}' not found.") from err
    except jinja2.TemplateError as err:
        line = _template_error_line(err, template)
        where = f"{template}:{line}" if line else str(template)
        raise exceptions.BakeConfigError(f"{where}: {err.message or err}") from err
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    dest = Path(dest_root) / digest / source_name(template)
    if not dest.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        partial = dest.with_name(f".{dest.name}.{os.getpid()}")
        partial.write_text(text, encoding="utf-8")
        os.replace(partial, dest)  # runs of a regression may render the same file at once
    return dest


class RecipePath(list):
    def __str__(self):
        return "-".join(self)


_D = TypeVar("_D", bound="StepData")


# ---------------------------------------------------------------------------
# Step data
# ---------------------------------------------------------------------------

def _list_inherit(child, parent):
    """Merge child list into parent list, preserving order and suppressing duplicates.

    Parent elements appear first; child elements are appended only if not
    already present in the merged list.  This ordering means that files
    declared in an included env/block take lower precedence than those
    declared directly on the inheriting block.
    """
    merged_list = parent.copy()
    for child_elem in child:
        if child_elem not in merged_list:
            merged_list.append(child_elem)
    return merged_list


def _dict_inherit(child, parent):
    """Merge dicts key by key: list values merge like lists, any other
    value keeps the child's when set and takes the parent's otherwise."""
    child = child.copy()
    for opt_k, opt_v in parent.items():
        if opt_k not in child:
            child[opt_k] = list(opt_v) if isinstance(opt_v, list) else opt_v
        elif isinstance(opt_v, list) and isinstance(child[opt_k], list):
            child[opt_k] = _list_inherit(child[opt_k], opt_v)
        elif not child[opt_k]:
            child[opt_k] = opt_v
    return child


def _merge_fields(dst: "StepData", src: "StepData", names) -> None:
    """Merge the named fields of `src` (an include) into `dst`: lists and
    dicts as above, any other value keeps dst's when set."""
    for name in names:
        mine, theirs = getattr(dst, name), getattr(src, name)
        if isinstance(mine, list):
            setattr(dst, name, _list_inherit(mine, theirs))
        elif isinstance(mine, dict):
            setattr(dst, name, _dict_inherit(mine, theirs))
        else:
            setattr(dst, name, mine or theirs)


def cell_role_vars(libs) -> dict:
    """The template variables of the cell roles of a block's libraries
    (lib(cells=...)): $BAKE_CELLS_<ROLE>, the names of the role's cells (a
    site role: its sites) from every library, in the block's library order,
    and $BAKE_CELL_DATA, {role: [{"name", "lib", and "pin" for a tie}]}, for
    scripts reading bake_vars.json. Every role is defined, empty when no
    library fills it."""
    from .manifest import CellRoles  # pylint: disable=import-outside-toplevel  # manifest.py imports this module
    names: dict[str, list] = {role: [] for role in CellRoles.names()}
    data: dict[str, list] = {role: [] for role in CellRoles.names()}
    for lib in libs:
        for role, value in lib.cells.roles().items():
            for item in ([value] if isinstance(value, str) else value):
                name, pin = item if isinstance(item, tuple) else (item, None)
                if name in names[role]:
                    continue
                names[role].append(name)
                data[role].append({"name": name, "lib": lib.name, **({"pin": pin} if pin else {})})
    tpl: dict[str, Any] = {f"BAKE_CELLS_{role.upper()}": cells for role, cells in names.items()}
    tpl["BAKE_CELL_DATA"] = data
    return tpl


def output_root(manifest_dir) -> Path:
    """The directory the work directories go in: config.bake.output_dir,
    else work/ in `manifest_dir` (a block's: the directory of the manifest
    that declares it). One directory in it per design, named after it, and
    one per scratch_dir()."""
    if context.config.bake.output_dir:
        # Absolute, so that the flow, which runs in it, gets paths it can use.
        return Path(context.config.bake.output_dir).absolute()
    return Path(manifest_dir) / "work"


def _data_paths(data: "StepData") -> list[str]:
    """The absolute paths data's fields name, in order: strings (several
    words, as layout_info, are several paths), and those in lists and
    dicts. The data nested in it (macros) is not looked into."""
    found: list[str] = []

    def walk(value):
        if isinstance(value, str):
            found.extend(w for w in value.split() if os.path.isabs(w))
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)

    for f in dataclasses.fields(data):
        walk(getattr(data, f.name))
    return found


def _is_within(path: str, directory: str) -> bool:
    path = os.path.abspath(path)
    return path != directory and os.path.commonpath([path, directory]) == directory


def _produced(path: str) -> bool:
    """Whether an output is there: a file, or a directory (a library a flow
    hands on whole)."""
    return Path(path).is_file() or Path(path).is_dir()


def kind_names(kinds) -> str:
    """How a message names a tuple of StepData kinds: "rtl or lib"."""
    names = [k.kind for k in kinds]
    return " or ".join(names) if all(names) else "any"


def converting_steps(src: type, targets: tuple) -> list:
    """Registered steps that take `src` data and produce one of `targets`;
    not `release`, which turns nothing: it stands for a release of the block."""
    return [name for name, cls in context.steps.items()
            if name != "release" and issubclass(src, cls.consumes) and cls.produces is not None
            and issubclass(cls.produces, targets)]


@dataclass
class StepData:
    """Pipeline state threaded through every step in a recipe.

    StepData is the base of the data *kinds*.  Each kind is one form a design
    takes along a recipe: RtlData (RTL), LibData (an implemented block: a
    netlist and its abstracts), and any kind a loaded manifest defines, such
    as rdl2verilog's RdlData.  A step declares the kinds it takes and the
    kind it gives (Step.consumes, Step.produces), and the recipe checks them.

    The base holds what every kind carries.  The identity fields say which
    block, manifest directory and test the recipe runs for; they never change
    along the chain.  All other fields are the *current* working state:
    initialised from the manifest objects by create() and freely modifiable
    by steps.  No manifest object is kept here — a step cannot reach back
    into the BlockSpec/EnvSpec, so nothing a step does can corrupt the
    registered manifest.

    Attributes
    ----------
    block, block_dir, test
        Block name, directory of the manifest that defined it, and the name of
        the test the recipe runs with ("" when none is needed).

    project
        Name of the block's project, whose options the flows see as
        $BAKE_PROJ_* ("" for an unnamed top project).

    top
        The design's top unit: a module for RTL and netlists. For lib data
        (an implemented block) it is the cell, the netlist's top module.

    top_parameters
        Overrides of the top's parameters, {name: value}, applied wherever
        a step elaborates the top: RTL only (a netlist is elaborated
        already), and never inherited through an include.

    cell
        The name of the implemented design, the top module of the netlist
        its implementation writes and the cell of its abstracts and layout;
        "" for the top (cell_name).

    vrf_top … default_sim
        Test-derived working state.  VrfStep consumes these; a user step
        may transform them before vrf runs.  Every kind carries them, since
        a test runs on the block whatever form it has reached.

    recipe_prefix, is_last
        Bookkeeping set by the Recipe orchestrator: the steps executed before
        this one, and whether this step is the last in the recipe.
    """

    # How messages and listings name the kind ("rtl", "lib", ...); "" for the
    # base, which carries only an environment's test state.
    kind: ClassVar[str] = ""
    # The kinds an include into a design of this kind may resolve to.
    accepts: ClassVar[tuple] = ()

    # ── Identity ─────────────────────────────────────────────────────────────
    block:     str = ""
    block_dir: str = ""
    test:      str = ""
    project:   str = ""
    top:       str = ""
    top_parameters: dict = field(default_factory=dict)
    cell:      str = ""
    # For a variant (variant()), the block it copies, whose flow copies and
    # per-block settings it uses; "" otherwise
    base_block: str = ""

    # ── Mutable test-derived working state ───────────────────────────────────
    vrf_top:           str  = ""
    vrf_files:         list = field(default_factory=list)  # list[str]
    vrf_incdirs:       list = field(default_factory=list)
    vrf_libs:          list = field(default_factory=list)  # list[LibSpec | MacroSpec], resolved
    vrf_defines:       list = field(default_factory=list)
    vrf_options:       dict = field(default_factory=dict)
    vrf_runtime_options: dict = field(default_factory=dict)
    vrf_framework:     str  = ""
    vrf_framework_top: str  = ""
    default_sim:       str  = ""
    vrf_pass_regex:    str  = ""
    vrf_fail_regex:    str  = ""
    vrf_outputs:       list = field(default_factory=list)  # files the test writes, relative to its directory
    sim_outputs:       list = field(default_factory=list)  # the same, absolute, once vrf ran: for the next steps

    # ── Bookkeeping ──────────────────────────────────────────────────────────
    recipe_prefix: RecipePath = field(default_factory=RecipePath)
    is_last:       bool       = False

    _TEST_FIELDS: ClassVar[tuple] = (
        "vrf_top", "vrf_files", "vrf_incdirs", "vrf_libs", "vrf_defines",
        "vrf_options", "vrf_runtime_options", "vrf_framework", "vrf_framework_top", "default_sim",
        "vrf_pass_regex", "vrf_fail_regex", "vrf_outputs",
    )

    @property
    def cell_name(self) -> str:
        """The name of the implemented design: `cell`, or the top."""
        return self.cell or self.top

    def copy(self: _D) -> _D:
        """Return a copy whose lists and dicts are independent of this one.

        Containers are copied one level deep (lists inside the corner dicts
        included), and data nested in a list (RtlData.macros) is copied in
        turn, so that a step appending to its output data cannot alter the
        data of the steps before it."""
        changes: dict[str, Any] = {}
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            if isinstance(value, RecipePath):
                changes[f.name] = RecipePath(value)
            elif isinstance(value, list):
                changes[f.name] = [v.copy() if isinstance(v, StepData) else v for v in value]
            elif isinstance(value, dict):
                changes[f.name] = {
                    k: list(v) if isinstance(v, list) else v for k, v in value.items()
                }
        return dataclasses.replace(self, **changes)

    def convert(self, cls: type[_D], **fields) -> _D:
        """This data as another kind: a `cls` carrying a copy of the base
        fields (identity, test state, bookkeeping) and the given ones.  A
        step whose output is of a different kind builds it this way."""
        copied = self.copy()
        base = {f.name: getattr(copied, f.name) for f in dataclasses.fields(StepData)}
        return cls(**{**base, **fields})

    def extend(self, data: StepData):
        """Merge `data` (an included env or block) into this working state.

        The test state merges from either.  A block's design fields merge
        according to the two kinds (absorb()); an env carries none."""
        _merge_fields(self, data, self._TEST_FIELDS)
        if type(data) is not StepData:
            self.absorb(data)

    def absorb(self, data: StepData) -> None:
        """Merge the design fields of an included block of kind `data.kind`.
        A kind that accepts includes overrides this."""
        raise exceptions.BakeManifestError(
            f"Block '{self.block}' is {self.kind or 'a design'} and cannot include "
            f"block '{data.block}', which is {data.kind}."
        )

    def _include_refusal(self, dep_name: str, recipe: str, data: StepData):
        what = f"'{dep_name}'" if recipe == "rtl" else f"'{dep_name}' after {recipe}"
        msg = f"Block '{self.block}' is {self.kind} and cannot include {what}, which is {data.kind}"
        if not self.accepts:
            return exceptions.BakeManifestError(f"{msg}: a {self.kind} block includes nothing.")
        steps = converting_steps(type(data), self.accepts)
        if steps:
            suggested = steps[0] if recipe == "rtl" else f"{recipe}-{steps[0]}"
            msg += (f". Include it with a recipe that turns it into {kind_names(self.accepts)}, "
                    f"e.g. {{\"{dep_name}\": \"{suggested}\"}}")
        return exceptions.BakeManifestError(msg + ".")

    def _set_test(self, env: "EnvSpec"):
        self.test              = env.name
        self.vrf_top           = env.vrf_top
        self.vrf_files         = list(env.vrf_files)
        self.vrf_incdirs       = list(env.vrf_incdirs)
        self.vrf_libs          = list(env.resolved_libs)
        self.vrf_defines       = list(env.vrf_defines)
        self.vrf_options       = {k: list(v) if isinstance(v, list) else v
                                  for k, v in env.vrf_options.items()}
        self.vrf_runtime_options = {k: list(v) if isinstance(v, list) else v
                                    for k, v in env.vrf_runtime_options.items()}
        self.vrf_framework     = env.vrf_framework
        self.vrf_framework_top = env.vrf_framework_top
        self.default_sim       = env.default_sim
        self.vrf_pass_regex    = env.vrf_pass_regex
        self.vrf_fail_regex    = env.vrf_fail_regex
        self.vrf_outputs       = list(env.vrf_outputs)

    def _process_env_includes(self, env):
        for dep_name in env.includes:
            logging.debug(
                "Processing env include '%s' for test '%s'",
                dep_name, env.name,
            )
            if dep_name not in context.envs:
                raise exceptions.BakeIncludeError(
                    f"Include {dep_name}: env not found"
                )

            data = StepData.create(env=context.envs[dep_name])
            self.extend(data)

    def _process_block_includes(self, block, dependencies, visiting):
        for dep_name, dep_recipe_str in block.includes.items():
            logging.debug(
                "Processing block include '%s' (recipe='%s') for block '%s'",
                dep_name, dep_recipe_str, block.name,
            )
            if dep_name not in context.blocks:
                raise exceptions.BakeIncludeError(
                    f"Include {dep_name}: block not found"
                )
            if dep_name in visiting:
                cycle = " -> ".join(list(visiting) + [dep_name])
                raise exceptions.BakeManifestError(f"Include cycle detected: {cycle}")

            if dep_recipe_str == "rtl":
                # Include as declared: the block's own data, whatever its kind.
                data = StepData.create(
                    block=context.blocks[dep_name],
                    dependencies=dependencies,
                    _visiting=visiting,
                )
            else:
                # Recipe include: the dependency's outputs stand in for its
                # RTL.  Elaboration does not require them to exist; whether
                # they are missing or stale is decided when the recipe runs,
                # and the dependency is built first (see cli.run).
                dep_recipe = Recipe(dep_name, dep_recipe_str)
                dep_recipe.elaborate(_visiting=visiting)
                dependencies.append(dep_recipe)
                data = dep_recipe.last_step.handed_on
                logging.debug(
                    "Include '%s/%s' resolved to outputdir: %s",
                    dep_name, dep_recipe_str, dep_recipe.last_step.outputdir,
                )

            if not isinstance(data, self.accepts):
                raise self._include_refusal(dep_name, dep_recipe_str, data)
            self.extend(data)

    @staticmethod
    def create(block: Optional["DesignSpec"] = None, env: Optional["EnvSpec"] = None,
               dependencies: Optional[list] = None, _visiting: tuple = ()) -> "StepData":
        """Build the initial working state from a block and/or test.

        The block builds its own data, of its kind (DesignSpec.to_data());
        without one the result is a plain StepData holding the test state.
        Recipe-form includes are elaborated and appended to `dependencies`
        (a list of Recipe objects) so that the caller can build them first.
        """
        if dependencies is None:
            dependencies = []

        obj = block.to_data() if block else StepData()
        if block:
            obj.project = block.project
        if env:
            obj._set_test(env)
            obj._process_env_includes(env)
        if block:
            obj._process_block_includes(block, dependencies, _visiting + (block.name,))
            _check_cells(obj)

        return obj

    @staticmethod
    def _block_libs(block: "BlockSpec | MacroSpec") -> list:
        """The block's libraries: its own libs=[...], or config.bake.default_libs
        when it declares none, so that a project sets its libraries once and a
        block (shared IP, say) is implementable wherever it is used. Resolved
        here, at elaboration, so that steps never need the registry."""
        if block.libs:
            return list(block.resolved_libs)
        names = list(context.config.bake.default_libs)
        if not names:
            return []
        logging.debug("Block '%s' declares no libs; using default libs %s", block.name, ", ".join(names))
        libs = []
        for name in names:
            if name not in context.libs:
                raise exceptions.BakeManifestError(
                    f"config.bake.default_libs names '{name}', which is not a registered library."
                )
            libs.append(context.libs[name])
        return libs

    @staticmethod
    def create_from_env(env: "EnvSpec"):
        return StepData.create(env=env)

    @staticmethod
    def create_from_block(block: "DesignSpec"):
        return StepData.create(block=block)


@dataclass
class LibData(StepData):
    """An implemented block: its netlist and the abstracts (LEF, Liberty per
    corner) a parent needs to integrate it as a hard macro.  What impl
    produces, and what a macro() starts as."""

    kind: ClassVar[str] = "lib"

    netlist_files:   list = field(default_factory=list)   # gate-level Verilog, the macros' included
    netlist_incdirs: list = field(default_factory=list)
    liberty_files:   dict = field(default_factory=dict)   # {corner: [files]}
    si_files:        dict = field(default_factory=dict)   # {corner: [files]}
    layout_info:     str  = ""                            # LEF files, space-separated
    sdf_files:       dict = field(default_factory=dict)   # annotated delays {corner: file}
    libs:            list = field(default_factory=list)   # list[LibSpec]: the cells it is mapped to
    macros:          list = field(default_factory=list)   # list[LibData]: the hard macros it places
    # What sign-off tools read the layout from, if the flow writes it
    def_file:        str  = ""                            # the placed and routed design, power grid included
    physical_lef:    str  = ""                            # every LEF the DEF refers to
    sdc_file:        str  = ""                            # the constraints
    parasitics_files: dict = field(default_factory=dict)  # extracted parasitics {corner: file}
    # What a parent's sign-off reads, if the flow or the release has it
    stream_files:    list = field(default_factory=list)   # layout (GDS, OASIS) to merge into the parent's
    lvs_files:       list = field(default_factory=list)   # netlists for LVS (CDL, SPICE)
    # The parameters of the RTL top the netlist was elaborated with, for the
    # record (a release keeps them): a netlist takes none (top_parameters)
    parameters:      dict = field(default_factory=dict)


@dataclass
class RtlData(StepData):
    """A design in RTL: what tmr and impl take, and what vrf simulates.

    Implemented sub-blocks it includes are kept whole in `macros`, one LibData
    each: impl integrates them as hard macros from their abstracts, vrf
    simulates their netlists."""

    kind: ClassVar[str] = "rtl"

    rtl_files:   list = field(default_factory=list)   # list[str] absolute paths
    rtl_incdirs: list = field(default_factory=list)
    libs:        list = field(default_factory=list)   # list[LibSpec], resolved
    sdc_files:   list = field(default_factory=list)   # design constraints
    vcd_files:   dict = field(default_factory=dict)   # value change dump {corner: [files]}
    saif_files:  dict = field(default_factory=dict)   # switching activity {corner: [files]}
    macros:      list = field(default_factory=list)   # list[LibData]

    _DESIGN_FIELDS: ClassVar[tuple] = (
        "rtl_files", "rtl_incdirs", "libs", "sdc_files", "vcd_files", "saif_files", "macros",
    )

    def absorb(self, data: StepData) -> None:
        if isinstance(data, LibData):
            # An implemented sub-block: a macro, whose cell libraries the
            # design needs as well.
            self.macros = _list_inherit(self.macros, [data])
            self.libs   = _list_inherit(self.libs, data.libs)
        elif isinstance(data, RtlData):
            _merge_fields(self, data, self._DESIGN_FIELDS)
        else:
            super().absorb(data)


RtlData.accepts = (RtlData, LibData)


@dataclass
class RegressionData(StepData):
    """A regression: the runs the regression step executes, each one test of a
    block simulated by a recipe with one seed.

    `runs` holds one entry per test: {"block", "test", "recipe", "seeds",
    "options"}, where `seeds` lists one seed per run (None: a random one)
    and `options` are the `section.attribute=value` overrides given to its
    runs. `options` is the regression's own overrides: an included
    regression adds its runs after the including one's, with the including
    one's overrides after their own, so that they win."""

    kind: ClassVar[str] = "regression"

    runs:    list = field(default_factory=list)
    options: list = field(default_factory=list)

    def absorb(self, data: StepData) -> None:
        if isinstance(data, RegressionData):
            self.runs = self.runs + [{**run, "options": run["options"] + self.options} for run in data.runs]
        else:
            super().absorb(data)


RegressionData.accepts = (RegressionData,)


@dataclass
class SweepData(StepData):
    """A sweep: the variants the sweep step runs, each one run of a block's
    recipe with its own -o overrides.

    `runs` holds one entry per variant: {"name", "block", "recipe",
    "options", "variant_options"}, `options` being the sweep's common
    overrides followed by the variant's own, `variant_options` the latter.
    `desc` is the sweep's description (the question it answers) and
    `options` its common overrides, for the report."""

    kind: ClassVar[str] = "sweep"

    runs:    list = field(default_factory=list)
    desc:    str = ""
    options: list = field(default_factory=list)


SweepData.accepts = (SweepData,)


def _check_cells(data: StepData) -> None:
    """Refuse a design that holds two implemented blocks of the same cell, or
    one of its own cell: the netlists would define the module twice, and
    the layouts the cell. The same implemented block reached through two
    includes is one."""
    seen: dict = {}
    if data.cell_name:
        seen[data.cell_name] = ("", f"block '{data.block}' itself")

    def visit(macros):
        for macro in macros:
            key = (macro.block, str(macro.recipe_prefix))
            what = f"'{macro.block}'" + (f" after {macro.recipe_prefix}" if macro.recipe_prefix else "")
            other = seen.setdefault(macro.cell_name, (key, what)) if macro.cell_name else (key, what)
            if other[0] != key:
                raise exceptions.BakeManifestError(
                    f"Block '{data.block}' holds two designs of cell '{macro.cell_name}': {other[1]} "
                    f"and {what}. Each implemented block in a design needs a cell of its own: give "
                    f"one of them another name with cell= in its block()."
                )
            visit(macro.macros)

    visit(getattr(data, "macros", []))


def include_kind(owner: "DesignSpec", dep: "DesignSpec", recipe: str) -> type[StepData]:
    """The kind `dep` has once `recipe` ran on it, checked step by step and
    against what `owner` can include; raises BakeManifestError otherwise.

    Uses only the steps' declared signatures, so context.validate() can check
    every include before anything is elaborated."""
    kind = dep.data_type
    if recipe != "rtl":
        done: list = []
        for name in recipe.split("-"):
            step_cls = context.steps[name]
            if not issubclass(kind, step_cls.consumes):
                where = f"after {'-'.join(done)} " if done else ""
                raise exceptions.BakeManifestError(
                    f"Block '{owner.name}' includes '{dep.name}' with recipe '{recipe}': step "
                    f"{name} takes {kind_names(step_cls.consumes)}, and '{dep.name}' {where}is {kind.kind}."
                )
            kind = step_cls.produces or kind
            done.append(name)
    owner_kind = owner.data_type
    if not issubclass(kind, owner_kind.accepts):
        stand_in = owner_kind(block=owner.name)
        raise stand_in._include_refusal(dep.name, recipe, kind(block=dep.name))
    return kind


# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------

class Step(ABC):
    """Abstract base class for all bake steps.

    Subclasses must declare:
        name  -- short identifier used in recipe names, e.g. "vrf"

    and may declare the kinds of StepData they take and give:
        consumes  -- the kinds self.data may be (default: any)
        produces  -- the kind output_data is (default: the kind consumed)

    All block and test data is available via self.data (StepData).
    Step methods must not access context registries (context.libs,
    context.blocks, context.tests) — only self.data and self.config.
    """

    name: str
    default_flow = None
    require_test = False
    consumes: ClassVar[tuple[type[StepData], ...]] = (StepData,)
    produces: ClassVar[Optional[type[StepData]]] = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        step_name = getattr(cls, 'name', None)
        if step_name:
            if '-' in step_name:
                raise ValueError(
                    f"Step name '{step_name}' must not contain hyphens "
                    f"(hyphens are the recipe separator, e.g. 'tmr-impl-vrf')."
                )
            context.steps[step_name] = cls
            logging.debug("Registered step '%s' (%s)", step_name, cls.__name__)

    def __init__(self, data: StepData):
        self.data = data
        self.__flow = None
        self.previous_steps: list = []

    @property
    def flow(self):
        if self.__flow:
            return self.__flow

        flow_name = getattr(self.config, 'flow', None)
        if flow_name and flow_name in context.flows:
            return context.flows[flow_name]

        flow_name = getattr(self, 'default_flow', None)
        if flow_name and flow_name in context.flows:
            return context.flows[flow_name]

        raise exceptions.BakeInternalError(
            f"No valid default_flow ('{flow_name}') provided for step '{self.name}'."
        )

    @flow.setter
    def flow(self, value):
        self.__flow = value

    @property
    def recipe_path(self):
        return str(self.data.recipe_prefix) + ("-" if self.data.recipe_prefix else "") + self.name

    @classmethod
    def signature(cls) -> str:
        """The kinds the step takes and gives, for listings: "rtl -> lib",
        "rtl or lib"; "" for a step that takes any kind and keeps it."""
        takes = kind_names(cls.consumes)
        if cls.produces is None:
            return "" if takes == "any" else takes
        return f"{takes} -> {cls.produces.kind}"

    def check_kind(self) -> None:
        """Refuse data of a kind this step does not consume.

        Called by the recipe right before check_pre(), so an override of
        check_pre() cannot skip it."""
        if isinstance(self.data, self.consumes):
            return
        prefix = str(self.data.recipe_prefix)
        after = f" after {prefix}" if prefix else ""
        msg = (f"Step {self.name} cannot run on block '{self.data.block}'{after}: {self.name} takes "
               f"{kind_names(self.consumes)}, and the block{after} is {self.data.kind}.")
        steps = converting_steps(type(self.data), self.consumes)
        if steps:
            msg += (f" A step that turns {self.data.kind} into {kind_names(self.consumes)}: "
                    f"{', '.join(steps)} (e.g. recipe {prefix + '-' if prefix else ''}{steps[0]}-{self.name}).")
        raise exceptions.BakeManifestError(msg)

    def check_pre(self) -> None:
        """Verify that this step can consume self.data.

        Called during recipe elaboration, before anything runs, once the
        kind of self.data is known to be one the step consumes.  Raise a
        BakeRuntimeError (or subclass) describing what is missing or
        unsupported; the message is shown to the user as the reason the
        block/recipe combination cannot run.
        """
        return  # a hook: most steps consume anything  # noqa: B027

    def check_post(self):
        """Verify that expected output files were produced."""
        missing = [f for f in self.expected_outputs if not _produced(f)]
        if missing:
            missing_str = "\n".join("   -" + f for f in missing)
            raise exceptions.BakeRuntimeError(
                f"Step {self.recipe_path} for block {self.data.block} "
                f"did not produce all required files:\n{missing_str}"
            )
        if self.expected_outputs:
            logging.debug(
                "Step '%s' post-check passed (%d output files verified)",
                self.recipe_path, len(self.expected_outputs),
            )

    def clean(self) -> None:
        """Remove the work directory for this step."""
        if self.workdir.is_dir():
            logging.info("Cleaning work directory: %s", self.workdir)
            shutil.rmtree(self.workdir)
        else:
            logging.debug("Work directory does not exist, nothing to clean: %s", self.workdir)

    @property
    @abstractmethod
    def source_files(self):
        """List of source files consumed by this step."""

    @property
    @abstractmethod
    def output_files(self):
        """List of output files produced by this step."""

    @property
    def flow_options(self) -> dict:
        """The flow's options for this step: the flow's tpl_defaults overlaid
        with config.<step>.flow_options. A dict option merges key by key, so
        that every key the flow declares stays defined."""
        options = dict(self.flow.tpl_defaults)
        for name, value in (getattr(self.config, "flow_options", None) or {}).items():
            if isinstance(value, dict) and isinstance(options.get(name), dict):
                options[name] = {**options[name], **value}
            else:
                options[name] = value
        return options

    def _flow_extended(self) -> tuple[StepData, list[str]]:
        """(output_data as the flow extends it, the paths the flow added
        under the output directory)."""
        data = self.output_data
        try:
            hook = self.flow.output_data
        except exceptions.BakeRuntimeError:
            hook = None  # a step without a flow (release)
        if hook is None:
            return data, []
        before = set(_data_paths(data))
        extended = hook(self, data)
        if extended is None:
            raise exceptions.BakeManifestError(
                f"Flow '{self.flow.name}': its output_data returned nothing for step "
                f"{self.recipe_path} of block '{self.data.block}'; it returns the data it is given, "
                f"changed or not."
            )
        outputdir = os.path.abspath(self.outputdir)
        added = [p for p in dict.fromkeys(_data_paths(extended))
                 if p not in before and _is_within(p, outputdir)]
        return extended, added

    @property
    def handed_on(self) -> StepData:
        """What the step hands on to the next step or to the block that
        includes it: output_data, extended or replaced by the flow's
        output_data hook (FlowSpec.output_data)."""
        return self._flow_extended()[0]

    @property
    def expected_outputs(self) -> list[str]:
        """What a run must leave: output_files, and the paths the flow's
        output_data hook hands on from the output directory (files or
        directories)."""
        return list(dict.fromkeys([*self.output_files, *self._flow_extended()[1]]))

    def dry_run_note(self) -> str:
        """What a dry run says about the step besides whether it would run."""
        return ""

    def is_available(self) -> bool:
        try:
            return self.flow is not None
        except exceptions.BakeRuntimeError:
            return False

    @property
    def config(self):
        return getattr(context.config, self.name)

    @property
    def flow_copy_dir(self) -> Path:
        """Where `-p` puts the block's own copy of the flow:
        flow/<block>/<recipe>/."""
        return Path(self.data.block_dir) / "flow" / (self.data.base_block or self.data.block) / self.recipe_path

    @property
    def uses_flow_copy(self) -> bool:
        return self.flow_copy_dir.is_dir()

    @property
    def flowdir(self) -> Path:
        """The flow the step runs: the block's copy when `-p` populated one,
        the flow's own directory otherwise."""
        return self.flow_copy_dir if self.uses_flow_copy else Path(self.flow.dir)

    @property
    def workdir(self) -> Path:
        return output_root(self.data.block_dir) / self.data.block / self.recipe_path

    @property
    def outputdir(self) -> Path:
        return self.workdir / "output"

    @property
    def rendered_dir(self) -> Path:
        """Where the step's source templates (`*.tpl`) are rendered."""
        return self.workdir / "src"

    # ---------------------------------------------------------------------------
    # Up-to-date check
    # ---------------------------------------------------------------------------

    STAMP_NAME = ".bake_stamp.json"

    @property
    def stamp_path(self) -> Path:
        """The success stamp: written after a run completes and its outputs
        pass check_post(), removed before the flow starts. Its absence means
        the last run did not complete."""
        return self.workdir / self.STAMP_NAME

    def fingerprint(self) -> dict:
        """What the outputs were built from, besides the source files' contents:
        one digest per component so a mismatch can say which one changed.

        - `bake`:    the bake version
        - `tpl`:     the rendered template variables (config, -o overrides,
                     flow options, defines, ... — everything build_tpl_dict()
                     exposes to the flow)
        - `sources`: the list of source paths (a removed or added file changes
                     it even when the remaining files are untouched)
        - `flow`:    the contents of every file in the step's flow directory
        """
        def digest(data: str) -> str:
            return hashlib.sha256(data.encode("utf-8")).hexdigest()

        # How a run is watched is not what it builds: -v and -i do not
        # invalidate outputs.
        tpl_dict = {k: v for k, v in self.build_tpl_dict().items()
                    if k not in self._FINGERPRINT_IGNORED_VARS}

        return {
            "bake":    bake_version(),
            "tpl":     digest(json.dumps(tpl_dict, sort_keys=True, default=str)),
            "sources": digest(json.dumps(sorted(str(f) for f in self.source_files))),
            "flow":    tree_digest(self.flowdir),
        }

    _FINGERPRINT_IGNORED_VARS = ("BAKE_VERBOSITY", "BAKE_INTERACTIVE")
    _FINGERPRINT_LABELS = {
        "bake":    "bake version",
        "tpl":     "configuration (template variables)",
        "sources": "source file list",
        "flow":    "flow scripts",
    }

    def read_stamp(self) -> Optional[dict]:
        try:
            with open(self.stamp_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as err:
            logging.debug("Cannot read stamp %s: %s", self.stamp_path, err)
            return None

    def write_stamp(self, fingerprint: dict) -> None:
        with open(self.stamp_path, "w", encoding="utf-8") as f:
            json.dump({"fingerprint": fingerprint}, f, indent=2)
            f.write("\n")

    def remove_stamp(self) -> None:
        try:
            self.stamp_path.unlink()
        except FileNotFoundError:
            pass

    def stale_reason(self, log: bool = False) -> Optional[str]:
        """Why this step has to run, or None when its outputs are up to date.

        A step is stale when it declares no outputs, an output is missing, the
        last run did not complete (no stamp), anything it was built from
        changed (fingerprint), or a source file is newer than the oldest
        output. Inputs are compared by mtime, following symlinks, so an
        edited PDK or IP file behind a link is noticed; outputs by the mtime
        of the entry the flow produced (a link counts as its own creation).
        With log=True the details are reported at INFO level (the reason
        itself is not: callers phrase it); listings and dry runs use log=False.
        """

        def info(msg, *args):
            if log:
                logging.info(msg, *args)

        def log_first_five(files):
            for f in files[:5]:
                info("   - %s", f)
            if len(files) > 5:
                info("   - …")

        outputs = self.expected_outputs
        if not outputs:
            logging.debug("Step '%s' declares no output files; will always run.", self.name)
            return "no output files declared"

        output_missing = [f for f in outputs if not _produced(f)]
        if output_missing:
            count = len(output_missing)
            info(
                "Step '%s' has %d output file%s missing (-v lists %s).",
                self.name, count, "" if count == 1 else "s", "it" if count == 1 else "them",
            )
            if log:
                for missing in output_missing:
                    logging.debug("   - %s", missing)
            return "output files missing"

        stamp = self.read_stamp()
        if stamp is None:
            info("The last run of step '%s' did not complete.", self.name)
            return "last run did not complete"

        current = self.fingerprint()
        previous = stamp.get("fingerprint", {})
        changed = [k for k in current if previous.get(k) != current[k]]
        if changed:
            what = ", ".join(self._FINGERPRINT_LABELS[k] for k in changed)
            info("Step '%s' was built with a different %s.", self.name, what)
            return f"{what} changed"

        oldest_out  = min(outputs, key=lambda f: Path(f).lstat().st_mtime)
        oldest_mtime = Path(oldest_out).lstat().st_mtime
        oldest_time  = datetime.datetime.fromtimestamp(oldest_mtime)
        newer_files  = [f for f in self.source_files if Path(f).stat().st_mtime > oldest_mtime]
        if newer_files:
            info(
                "Source files are newer than oldest output '%s' (modified %s) for step '%s':",
                Path(oldest_out).name, oldest_time.strftime("%Y-%m-%d %H:%M:%S"), self.name,
            )
            log_first_five(newer_files)
            return "source files changed"

        logging.debug(
            "Step '%s' outputs are up-to-date (oldest output: %s, modified %s)",
            self.name, Path(oldest_out).name, oldest_time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        return None

    def run_required(self, log: bool = True) -> bool:
        """Return True if step execution is needed (see stale_reason)."""
        return self.stale_reason(log) is not None

    def run(self, force: Optional[bool] = None):
        """Execute the step unless its outputs are up to date, then verify
        them with check_post(); an up-to-date step is verified too.

        `force` defaults to the -f flag; cli.run passes False for dependency
        recipes so that -f only applies to the block the user asked for."""
        if force is None:
            force = context.config.bake.force
        if force:
            logging.info("Force flag set — running step '%s' unconditionally.", self.name)
        elif not self.run_required():
            logging.info("Output files are up-to-date, skipping step %s.", self.name)
            self.check_post()
            return
        self.copy_and_template()
        # No stamp while the flow runs: a failure, or an interrupted run,
        # leaves the step stale even when it wrote its output files.
        self.remove_stamp()
        fingerprint = self.fingerprint()
        self.execute_flow_step()
        self.check_post()
        self.write_stamp(fingerprint)

    VARS_FILE = "bake_vars.json"

    @property
    def vars_path(self) -> Path:
        """The template variables as JSON, written next to the expanded flow
        on every run; the flow finds it through $BAKE_VARS as well."""
        return self.workdir / self.VARS_FILE

    @staticmethod
    def render_tpl_value(value) -> str:
        """How a template variable appears in a .tpl file: a list is joined
        with spaces, a dict is written as JSON, anything else is str()'d.
        The JSON keeps the list."""
        if isinstance(value, (list, tuple)):
            return " ".join(str(v) for v in value)
        if isinstance(value, dict):
            return json.dumps(value, default=str)
        return str(value)

    def build_tpl_dict(self) -> dict:
        """Template variables available to every flow.

        Combines config.bake.tpl_dict, the step's own config.<step>.tpl_dict,
        the options of the block's project ($BAKE_PROJ_<OPTION>), the
        block/recipe identity, the cell roles of the block's libraries
        ($BAKE_CELLS_<ROLE>, cell_role_vars()), and the flow options: the flow's
        tpl_defaults overlaid with config.<step>.flow_options, exposed as
        $BAKE_FLOW_OPT_<NAME> (name upper-cased).  A dict option expands to
        one variable per key, $BAKE_FLOW_OPT_<NAME>_<KEY>, and an override
        merges into the flow's default dict key by key so that every key the
        flow declares stays defined.

        Values may be lists: they are space-joined in .tpl files and kept as
        lists in bake_vars.json (see render_tpl_value).
        """
        tpl_dict = dict(context.config.bake.tpl_dict)
        tpl_dict.update(getattr(self.config, "tpl_dict", None) or {})
        for key, value in context.project_vars(self.data.project).items():
            if key in tpl_dict:
                raise exceptions.BakeConfigError(
                    f"Template variable {key} comes both from an option of the project and "
                    f"from a tpl_dict: rename one of them."
                )
            tpl_dict[key] = value

        tpl_dict["BAKE_INTERACTIVE"] = int(context.config.bake.interactive)
        tpl_dict["BAKE_VERBOSITY"]   = context.config.bake.verbosity
        tpl_dict["BAKE_TOP"]         = self.data.top
        # What the step elaborates the top with, and the name of the design
        # it implements (block(parameters=..., cell=...))
        tpl_dict["BAKE_TOP_PARAMETERS"] = dict(self.data.top_parameters)
        tpl_dict["BAKE_CELL"]        = self.data.cell_name
        # A variant is its base block to the flow, which keys per-block
        # settings on the name; $BAKE_VARIANT tells them apart
        tpl_dict["BAKE_BLOCK"]       = self.data.base_block or self.data.block
        tpl_dict["BAKE_VARIANT"]     = self.data.block.partition("@")[2] if self.data.base_block else ""
        tpl_dict["BAKE_RECIPE"]      = str(self.data.recipe_prefix)
        # What the cells of the block's libraries are for (lib(cells=...))
        tpl_dict.update(cell_role_vars(getattr(self.data, "libs", [])))

        for opt_name, opt_val in self.flow_options.items():
            if isinstance(opt_val, dict):
                for key, val in opt_val.items():
                    tpl_dict[f"BAKE_FLOW_OPT_{opt_name.upper()}_{key.upper()}"] = val
            else:
                tpl_dict[f"BAKE_FLOW_OPT_{opt_name.upper()}"] = opt_val

        return tpl_dict

    # ---------------------------------------------------------------------------
    # File operations
    # ---------------------------------------------------------------------------

    def render_sources(self, tpl_dict: dict) -> dict:
        """Render the source templates among the template variables.

        A file the step hands its flow whose name ends in `.tpl` is a Jinja
        template of a source (render_source()): it is rendered with the
        step's template variables, lists kept as lists, and the flow gets the
        rendered file in its place. The step's source_files keep naming the
        template, so editing it makes the step stale like any source.
        """
        rendered: dict = {}

        def swap(value):
            if not (isinstance(value, (str, os.PathLike)) and str(value).endswith(SOURCE_TEMPLATE_SUFFIX)):
                return value
            src = str(value)
            if src not in rendered:
                if not Path(src).is_file():
                    return value
                rendered[src] = str(render_source(src, tpl_dict, self.rendered_dir))
                logging.info("Rendered source template %s: %s", src, rendered[src])
            return rendered[src]

        out = {}
        for key, value in tpl_dict.items():
            out[key] = [swap(v) for v in value] if isinstance(value, (list, tuple)) else swap(value)
        return out

    def copy_and_template(self):
        """Copy the flow directory tree into workdir, expanding *.tpl files,
        after rendering the source templates the flow is handed."""
        copy_method_map = {"copy": shutil.copy, "symlink": os.symlink}  # copy keeps the mode
        copy_method_key = context.config.bake.file_copy_method
        if copy_method_key not in copy_method_map:
            raise exceptions.BakeConfigError(
                "Invalid file copy method specified, check bake.file_copy_method"
            )
        copy_method = copy_method_map[copy_method_key]

        self.workdir.mkdir(parents=True, exist_ok=True)
        logging.debug(
            "Expanding flow directory '%s' → workdir '%s' (method=%s)",
            self.flowdir, self.workdir, copy_method_key,
        )

        tpl_dict = self.render_sources(self.build_tpl_dict())
        with open(self.vars_path, "w", encoding="utf-8") as f:
            json.dump(tpl_dict, f, indent=2, sort_keys=True, default=str)
            f.write("\n")
        rendered = {k: self.render_tpl_value(v) for k, v in tpl_dict.items()}

        for current_dir_src, subdirs, files in os.walk(self.flowdir):
            current_dir_src = Path(current_dir_src)
            current_dir_dest = self.workdir / current_dir_src.relative_to(self.flowdir)
            for subdir in subdirs:
                (current_dir_dest / subdir).mkdir(exist_ok=True)
            for subfile in files:
                subfile_src = current_dir_src / subfile
                if subfile == FLOW_RECORD and current_dir_src == self.flowdir:
                    continue
                if subfile_src.suffix == ".tpl":
                    subfile_dest = current_dir_dest / subfile_src.stem
                    logging.debug("Expanding template: %s → %s", subfile_src.name, subfile_dest.name)
                    with open(subfile_src, "r", encoding="utf-8") as f_in, \
                         open(subfile_dest, "w", encoding="utf-8") as f_out:
                        template = BakeTemplate(f_in.read())
                        try:
                            f_out.write(template.substitute(rendered))
                        except KeyError as err:
                            raise exceptions.BakeConfigError(
                                f"{subfile_src}: template variable {err} is undefined."
                            ) from err
                        except ValueError as err:
                            raise exceptions.BakeConfigError(f"{subfile_src}: {err}") from err
                    shutil.copymode(subfile_src, subfile_dest)
                else:
                    subfile_dest = current_dir_dest / subfile
                    if subfile_dest.exists() or subfile_dest.is_symlink():
                        subfile_dest.unlink()
                    copy_method(subfile_src, subfile_dest)

    # ---------------------------------------------------------------------------
    # The block's own copy of the flow (-p)
    # ---------------------------------------------------------------------------

    @property
    def command(self) -> str:
        """The command line that runs this step on its own."""
        test = f" -t {self.data.test}" if self.require_test and self.data.test else ""
        return f"bake {self.data.block} {self.recipe_path}{test}"

    def _flow_record_now(self) -> dict:
        return {
            "flow":   self.flow.name,
            "digest": tree_digest(self.flow.dir),
            "bake":   bake_version(),
            "git":    git_state(self.flow.dir),
        }

    def read_flow_record(self) -> Optional[dict]:
        try:
            with open(self.flow_copy_dir / FLOW_RECORD, "r", encoding="utf-8") as f:
                record = json.load(f)
        except (OSError, ValueError):
            return None
        return record if isinstance(record, dict) and "digest" in record else None

    def _write_flow_record(self, record: dict) -> None:
        # The repository's location is the populating user's: only the path
        # of the flow in it is kept.
        git = dict(record["git"], repo=None) if record["git"] else None
        with open(self.flow_copy_dir / FLOW_RECORD, "w", encoding="utf-8") as f:
            json.dump({**record, "git": git}, f, indent=2, sort_keys=True)
            f.write("\n")

    @staticmethod
    def _describe_origin(git: Optional[dict]) -> str:
        """" (commit abc123)", " (commit abc123 plus uncommitted changes)";
        "" outside git."""
        if not git:
            return ""
        dirty = " plus uncommitted changes" if git.get("dirty") else ""
        return f" (commit {git['commit'][:12]}{dirty})"

    def populate(self) -> None:
        """Copy the flow into flow_copy_dir, the block's own copy from then on,
        with a record of where it came from. A copy that exists is left as it
        is: it is recorded as based on the flow as it is now (after its
        changes have been merged into the copy, say)."""
        record = self._flow_record_now()
        copy_dir = self.flow_copy_dir
        if not copy_dir.is_dir():
            logging.info("Populating flow directory for '%s' from '%s'%s → %s",
                         self.recipe_path, self.flow.dir, self._describe_origin(record["git"]), copy_dir)
            shutil.copytree(self.flow.dir, copy_dir)
            self._write_flow_record(record)
            logging.info("`%s` runs this copy from now on: edit it to customise the flow, or "
                         "delete it to run flow '%s' itself again.", self.command, self.flow.name)
            return

        old = self.read_flow_record()
        if old and old.get("flow") == record["flow"] and old["digest"] == record["digest"]:
            logging.info("The copy in %s is already based on flow '%s' as it is now: nothing to do.",
                         copy_dir, self.flow.name)
            return
        self._write_flow_record(record)
        logging.info("The copy in %s is left as it is, and recorded as based on flow '%s' as it is "
                     "now%s. To start over from the flow instead, delete the copy and run -p again.",
                     copy_dir, self.flow.name, self._describe_origin(record["git"]))

    def update_flow(self) -> bool:
        """Bring the block's copy of the flow up to date with the flow, file by
        file, as a three-way merge: the base is the flow's files at the commit
        the copy was recorded at, the copy is the block's, the new is the flow
        as it is now. Returns False when some file could not be merged (it
        has conflict markers, or was left as it is). Without conflicts, records the
        flow as it is now as the copy's base; with them the record is left as it was."""
        copy_dir = self.flow_copy_dir
        if not copy_dir.is_dir():
            raise exceptions.BakeRuntimeError(
                f"There is no copy of flow '{self.flow.name}' for {self.recipe_path} in {copy_dir}: "
                f"`{self.command} -p` makes one.")
        old = self.read_flow_record()
        if old is None:
            raise exceptions.BakeRuntimeError(
                f"The copy in {copy_dir} has no populate record ({FLOW_RECORD}), so its base is unknown: "
                f"merge it by hand, then `{self.command} -p` records it.")
        if old.get("flow") != self.flow.name:
            raise exceptions.BakeRuntimeError(
                f"The copy in {copy_dir} was populated from flow '{old.get('flow')}', but "
                f"{self.recipe_path} now uses flow '{self.flow.name}'.")
        old_git = old.get("git")
        if not old_git or not old_git.get("commit"):
            raise exceptions.BakeRuntimeError(
                f"The copy in {copy_dir} was recorded from a flow outside a git repository, so its "
                f"base cannot be recovered: merge it by hand, then `{self.command} -p` records it.")
        if old_git.get("dirty"):
            raise exceptions.BakeRuntimeError(
                f"The copy in {copy_dir} was recorded from a flow with uncommitted changes "
                f"({old_git['commit'][:12]}), so its base cannot be recovered: merge it by hand, "
                f"then `{self.command} -p` records it.")
        new_git = git_state(self.flow.dir)
        if not new_git:
            raise exceptions.BakeRuntimeError(f"Flow '{self.flow.name}' in {self.flow.dir} is not in a git repository.")
        commit, base_path = old_git["commit"], old_git["path"]
        top = new_git["repo"]
        if _git(top, "cat-file", "-e", f"{commit}^{{commit}}") is None:
            raise exceptions.BakeRuntimeError(
                f"Commit {commit[:12]}, the base of the copy in {copy_dir}, is not in the repository of "
                f"flow '{self.flow.name}' ({top}): a shallow clone or rewritten history. Merge by hand, "
                f"then `{self.command} -p` records it.")
        tree = f"{commit}:{base_path}" if base_path != "." else commit
        listing = _git_bytes(top, "ls-tree", "-r", "-z", "--name-only", tree)
        if listing is None:
            raise exceptions.BakeRuntimeError(f"Commit {commit[:12]} has no directory {base_path} in {top}.")
        base_names = [n for n in listing.decode("utf-8").split("\0") if n and n != FLOW_RECORD]

        def base_file(name):
            spec = f"{commit}:{name}" if base_path == "." else f"{commit}:{base_path}/{name}"
            return _git_bytes(top, "show", spec)

        copy_files, new_files = _tree_files(copy_dir), _tree_files(Path(self.flow.dir))
        summary: dict = {k: [] for k in ("replaced", "kept", "merged", "conflicts", "added", "removed", "reported")}
        for name in sorted(set(base_names) | set(copy_files) | set(new_files)):
            base = base_file(name) if name in base_names else None
            copy = copy_files[name].read_bytes() if name in copy_files else None
            new = new_files[name].read_bytes() if name in new_files else None
            dest = copy_dir / name
            if copy == new:
                continue
            if base is None:
                if copy is None:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(new_files[name], dest)
                    summary["added"].append(name)
                elif new is not None:
                    summary["kept"].append(f"{name} (the block's own file; the flow now has one of that name)")
                continue
            if copy is None:
                # The block deleted a file the flow has: keep it deleted.
                if new is not None and new != base:
                    summary["reported"].append(f"{name} (deleted in the copy, changed in the flow)")
                continue
            if new is None:
                if copy == base:
                    dest.unlink()
                    summary["removed"].append(name)
                else:
                    summary["reported"].append(f"{name} (removed from the flow, changed in the copy: kept)")
                continue
            if copy == base:
                shutil.copy2(new_files[name], dest)
                summary["replaced"].append(name)
            elif new == base:
                summary["kept"].append(name)
            elif self._merge_file(dest, base, new):
                summary["merged"].append(name)
            else:
                summary["conflicts"].append(name)

        conflicts = bool(summary["conflicts"])
        if not conflicts:
            self._write_flow_record(self._flow_record_now())
            logging.info("Copy in %s brought from commit %s to the flow as it is now%s.", copy_dir, commit[:12],
                         self._describe_origin(new_git))
        titles = {"replaced": "replaced with the flow's", "kept": "kept (changed in the copy only)",
                  "merged": "merged", "conflicts": "CONFLICTS (resolve the markers in the copy)",
                  "added": "added", "removed": "removed (the flow dropped them)",
                  "reported": "reported"}
        for key, title in titles.items():
            for name in summary[key]:
                (logging.warning if key in ("conflicts", "reported") else logging.info)("   %s: %s", title, name)
        logging.info("Summary: %s.", ", ".join(f"{len(summary[k])} {k}" for k in summary))
        if conflicts:
            logging.warning("The copy is not recorded as up to date yet: resolve the conflict markers in %s, then "
                            "run `%s -p` to record it as based on the flow as it is now. Do not run "
                            "--update-flow again before: it would merge the markers.", copy_dir, self.command)
        return not conflicts

    @staticmethod
    def _merge_file(dest: Path, base: bytes, new: bytes) -> bool:
        """Merge new into the copy at dest, relative to base, in place (git merge-file);
        False on conflicts (markers written) or when git cannot merge the file (binary)."""
        with tempfile.TemporaryDirectory() as tmp:
            base_path, new_path = Path(tmp) / "base", Path(tmp) / "new"
            base_path.write_bytes(base)
            new_path.write_bytes(new)
            proc = subprocess.run(["git", "merge-file", "-L", "copy", "-L", "base", "-L", "flow",
                                   str(dest), str(base_path), str(new_path)], capture_output=True, check=False)
        return proc.returncode == 0

    def report_flow(self) -> None:
        """Say which flow the step runs; warn when the block's copy was
        populated from a flow that has changed since."""
        if not self.uses_flow_copy:
            logging.info("Flow: '%s' from %s", self.flow.name, self.flow.dir)
            return
        copy_dir = self.flow_copy_dir
        logging.info("Flow: the block's copy in %s", copy_dir)
        record = self.read_flow_record()
        if record is None:
            logging.info("   It has no populate record, so changes to flow '%s' cannot be detected; "
                         "`%s -p` records it as based on the flow as it is now.", self.flow.name, self.command)
            return
        if record.get("flow") != self.flow.name:
            logging.warning("The copy in %s was populated from flow '%s', but %s now uses flow '%s'.",
                            copy_dir, record.get("flow"), self.recipe_path, self.flow.name)
            return
        if tree_digest(self.flow.dir) == record["digest"]:
            return

        old_git, new_git = record.get("git"), git_state(self.flow.dir)
        logging.warning("Flow '%s' has changed since its copy in %s was populated%s.",
                        self.flow.name, copy_dir, self._describe_origin(old_git))
        if old_git and new_git and old_git.get("path") == new_git["path"]:
            logging.warning("   What changed: git -C %s diff %s -- %s",
                            new_git["repo"], old_git["commit"][:12], new_git["path"])
        elif record.get("bake") != bake_version():
            logging.warning("   It was populated with bake %s; this is bake %s.", record.get("bake"), bake_version())
        if tree_digest(copy_dir) == record["digest"]:
            logging.warning("   The copy was never modified: delete it to run the updated flow.")
        else:
            logging.warning("   Merge the changes into the copy, then run `%s -p` to record it as up to date.",
                            self.command)
            if old_git and old_git.get("commit") and not old_git.get("dirty"):
                logging.warning("   `%s --update-flow` does the merge.", self.command)

    def execute_flow_step(self):
        """Execute the flow step entry point inside the correct directory.

        Every process the flow starts is tracked (bake/procs.py): an interrupt
        of bake (SIGINT, SIGTERM, SIGHUP) is passed on to all of them, a
        second one kills them, and those left when the flow's script exits
        are ended.  An interrupted step fails, whatever its script returns.
        """
        start_time = time.monotonic()
        heartbeat_stop = threading.Event()

        def heartbeat():
            # Suppress periodic progress messages when running interactively;
            # the user is already watching the tool's own output.
            if context.config.bake.interactive:
                return
            while not heartbeat_stop.wait(60):
                elapsed = time.monotonic() - start_time
                logging.info("Step %s still running — %s elapsed", self.name, _fmt_elapsed(elapsed))

        run_cmd        = self.flow.run_cmd
        run_cmd_path   = Path(run_cmd)
        run_dir        = self.workdir / run_cmd_path.parent
        run_executable = run_cmd_path.name
        if run_cmd_path.suffix == ".py" and _looks_up_python(run_dir / run_executable):
            # A Python flow that leaves its interpreter to PATH runs under bake's
            # own, which has bake and the tools whose flows import them
            # (rdl2verilog's does), rather than whichever python3 is first on
            # PATH. A shebang naming an interpreter is obeyed.
            command = f"{shlex.quote(sys.executable)} {shlex.quote(run_executable)}"
        else:
            command = "./" + run_executable

        tracker = procs.track()
        logging.debug(
            "Executing step '%s': %s (cwd=%s, processes tracked by %s)",
            self.recipe_path, command, run_dir, tracker.mechanism,
        )

        handled = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        backups = {signum: signal.getsignal(signum) for signum in handled}
        for signum in handled:
            signal.signal(signum, lambda signum, _frame: tracker.interrupt(signum))
        env = dict(os.environ, BAKE_VARS=str(self.vars_path.resolve()))
        try:
            try:
                # A tracker's preexec only makes system calls (open, write, close).
                proc = subprocess.Popen(  # pylint: disable=subprocess-popen-preexec-fn
                    tracker.command(command), shell=True, cwd=run_dir,
                    env=env, start_new_session=True, preexec_fn=tracker.preexec)
            except subprocess.SubprocessError as err:
                # the step's process could not move into its cgroup
                raise exceptions.BakeRuntimeError(
                    f"Cannot start step '{self.recipe_path}' in {tracker.where} ({err}); "
                    "-o bake.process_tracking=subreaper runs it without a cgroup."
                ) from err
            with proc:
                tracker.started(proc)
                heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
                heartbeat_thread.start()
                try:
                    while True:
                        try:
                            proc.wait(timeout=1)
                            break
                        except subprocess.TimeoutExpired:
                            tracker.poll()
                finally:
                    heartbeat_stop.set()
                    heartbeat_thread.join()
                    tracker.end(context.config.bake.kill_grace)
        finally:
            for signum, handler in backups.items():
                signal.signal(signum, handler)
            tracker.close()

        elapsed = _fmt_elapsed(time.monotonic() - start_time)
        if tracker.signal_name:
            logging.error("Step '%s' interrupted by %s after %s", self.recipe_path, tracker.signal_name, elapsed)
            raise exceptions.BakeStepExecutionError(
                f"{run_dir / run_cmd} interrupted by {tracker.signal_name}."
            )
        if proc.returncode:
            logging.error(
                "Step '%s' failed with return code %d after %s",
                self.recipe_path, proc.returncode, elapsed,
            )
            raise exceptions.BakeStepExecutionError(
                f"Non-zero return code while executing {run_dir / run_cmd}."
            )

        logging.info("Step %s completed in %s", self.name, elapsed)

    @property
    def output_data(self):
        data = self.data.copy()
        data.recipe_prefix = RecipePath(list(self.data.recipe_prefix) + [self.name])
        return data


# ---------------------------------------------------------------------------
# Main orchestration entry point
# ---------------------------------------------------------------------------

# The releases of the variants being elaborated, innermost last: they take
# precedence over config.release.use for what is elaborated under them
_RELEASE_OVERRIDES: list = []


@contextlib.contextmanager
def variant_releases(spec):
    """While elaborating what is under `spec`: its releases first, when it
    is a variant (variant()) that names some."""
    overrides = getattr(spec, "release", None) if spec.manifest_function == "variant" else None
    if overrides:
        _RELEASE_OVERRIDES.append(overrides)
    try:
        yield
    finally:
        if overrides:
            _RELEASE_OVERRIDES.pop()


class Recipe:
    """An ordered series of steps applied to one block.

    After elaborate(), `steps` holds the instantiated Step objects, `data` the
    StepData before and after each of them, and `dependencies` the Recipe
    objects that the block's recipe-form includes require (direct ones; each
    carries its own dependencies in turn).
    """

    def __init__(self, block_name, recipe):
        self.block_name   = block_name
        self.recipe       = recipe.split("-")
        self.steps        = []
        self.data         = []
        self.dependencies = []
        # A recipe starting with `release` (see _resolve_release): the
        # version used, or the fallback recipe that runs in its place
        self.release_version  = ""
        self.release_fallback = ""

    @property
    def key(self):
        return (self.block_name, "-".join(self.recipe))

    @property
    def last_step(self):
        return self.steps[-1] if self.steps else None

    def all_dependencies(self) -> list:
        """Every dependency recipe, transitively, in build order and without
        duplicates (the same block/recipe reached twice is listed once)."""
        ordered, seen = [], set()

        def visit(recipe):
            for dep in recipe.dependencies:
                visit(dep)
                if dep.key not in seen:
                    seen.add(dep.key)
                    ordered.append(dep)

        visit(self)
        return ordered

    def _resolve_release(self, block) -> Optional["Step"]:
        """For a recipe that starts with `release`: the step standing for
        the release config.release.use selects for the block, or None after
        replacing `release` with the block's fallback recipe. A block that
        only exists as releases (external()) must have one selected. Other
        recipes: None, after checking `release` is not further down."""
        cfg = context.config.release
        use = {**cfg.use}
        for override in _RELEASE_OVERRIDES:
            use.update(override)
        if "release" in self.recipe[1:]:
            raise exceptions.BakeManifestError(
                f"Recipe '{'-'.join(self.recipe)}' for block '{block.name}': release can only be "
                f"the first step of a recipe, which it builds the block for (e.g. release-lef2oa)."
            )
        external = block.manifest_function == "external"
        if self.recipe[0] != "release":
            if external and self.recipe != ["publish"]:
                raise exceptions.BakeManifestError(
                    f"Block '{block.name}' is external: it only exists as releases, so it takes "
                    f"recipes that start with release (e.g. {{\"{block.name}\": \"release\"}}), "
                    f"and publish, which makes a release from its source file."
                )
            return None

        version = use.get(block.name, "")
        if not version:
            if external:
                raise exceptions.BakeManifestError(
                    f"Block '{block.name}' is external: select one of its releases with "
                    f"config.release.use[\"{block.name}\"] (or -o release.use.{block.name}=<version>)."
                )
            fallback = getattr(block, "release_recipe", "") or cfg.recipe
            parts = fallback.split("-")
            if "release" in parts or not all(parts):
                raise exceptions.BakeManifestError(
                    f"Block '{block.name}': the fallback recipe '{fallback}' of a release include must "
                    f"build the block (e.g. impl), not start from a release."
                )
            logging.debug("Block '%s': no release selected; the fallback recipe '%s' builds it",
                          block.name, fallback)
            self.release_fallback = fallback
            self.recipe = parts + self.recipe[1:]
            return None

        from . import release as releases  # pylint: disable=import-outside-toplevel  # release.py imports this module
        roots = list(cfg.path)
        if not roots:
            raise exceptions.BakeManifestError(
                f"Block '{block.name}': config.release.use selects release {version}, but "
                f"config.release.path names no release root to find it in."
            )
        where = releases.find(roots, block.project, block.name, version)
        if where is None:
            found = [v for v, _ in releases.versions(roots, block.project, block.name)]
            raise exceptions.BakeManifestError(
                f"Block '{block.name}': no release {version} under {', '.join(str(r) for r in roots)}. "
                + (f"Its releases: {', '.join(found)}." if found else "It has no release there.")
            )
        rel = releases.Release.read(where)
        self._check_release_project(block, rel)

        def resolve_lib(name):
            return context.libs[name]

        data = releases.libdata_from_dict(rel.data, where, block.name, rel.cell or rel.top, resolve_lib,
                                          rel.name, rel.parameters)
        # The steps after it work in the block's directory, never in the release
        data.block_dir = block.dir
        data.project = block.project
        self.release_version = version
        return context.steps["release"](data, release=rel, release_dir=where)

    @staticmethod
    def _check_release_project(block, rel) -> None:
        """Refuse a release built in another project, or with other values
        of the project's options than this run's."""
        recorded = rel.project or {}
        if recorded.get("name", "") != block.project:
            raise exceptions.BakeManifestError(
                f"Release {rel.name} was built in project '{recorded.get('name', '')}', not "
                f"'{block.project}'."
            )
        project = context.projects.get(block.project)
        options = project.options if project is not None else None
        differ = []
        for key, value in (recorded.get("options") or {}).items():
            if options is None or key not in options._bake_attributes():  # pylint: disable=protected-access
                differ.append(f"{key}={value!r} (not an option of this project)")
                continue
            current = json.loads(json.dumps(getattr(options, key), default=str))
            if current != value:
                differ.append(f"{key}={value!r} (this run: {current!r})")
        if differ:
            raise exceptions.BakeManifestError(
                f"Release {rel.name} was built with other project options: {'; '.join(differ)}. "
                f"Select a release built with these options, or run with them."
            )

    def elaborate(self, resolve_test=False, _visiting: tuple = ()):
        if self.block_name not in context.blocks:
            raise exceptions.BakeRuntimeError(
                f"Block '{self.block_name}' not defined."
            )

        # Resolve block
        block = context.blocks[self.block_name]
        logging.debug("Elaborating recipe '%s' for block '%s'", "-".join(self.recipe), block.name)

        # A variant's releases hold for everything elaborated under it
        with variant_releases(block):
            self._elaborate(block, resolve_test, _visiting)

    def _elaborate(self, block, resolve_test, _visiting):

        # A recipe starting with `release`: the selected release stands for
        # the block, or its fallback recipe builds it
        release_step = self._resolve_release(block)

        # Validate all step names before any further elaboration so unknown
        # steps surface as a clean BakeRuntimeError instead of a raw KeyError.
        for step_name in self.recipe:
            if step_name not in context.steps:
                raise exceptions.BakeRuntimeError(
                    f"Cannot parse recipe '{'-'.join(self.recipe)}': unknown step '{step_name}'. "
                    f"Available steps: {list(context.steps.keys())}"
                )

        # Resolve test — use CLI selection or auto-select when only one exists.
        test = None
        if resolve_test:
            require_test = any(context.steps[s].require_test for s in self.recipe)
            if require_test:
                if context.config.bake.test:
                    test = context.find_test(context.config.bake.test, block.name)
                    if test is None:
                        raise exceptions.BakeRuntimeError(
                            f"No such test: {context.config.bake.test} (block '{block.name}')"
                        )
                    logging.debug("Using explicitly selected test '%s'", test.name)
                elif len(block.available_tests) == 1:
                    test = context.find_test(block.available_tests[0], block.name)
                    assert test is not None
                    logging.info("Auto-selecting test '%s' (only test for block '%s')", test.name, block.name)
                elif not block.available_tests:
                    raise exceptions.BakeManifestError(
                        f"Block '{block.name}' has no tests; the recipe "
                        f"'{'-'.join(self.recipe)}' needs one. Add a test() for it."
                    )
                else:
                    raise exceptions.BakeManifestError(
                        f"Block '{block.name}' has multiple tests: {block.available_tests}. "
                        f"Use -t <testname> to select one."
                    )
            else:
                logging.debug("No test required for recipe '%s'", "-".join(self.recipe))

        # Create initial StepData; recipe-form includes are elaborated here
        # and recorded as dependencies. A release replaces the block's own
        # data, includes and all: nothing of the block is built.
        self.steps        = []
        self.data         = []
        self.dependencies = []
        start = 0
        if release_step is not None:
            release_step.data.is_last = len(self.recipe) == 1
            if test is not None:
                release_step.data._set_test(test)
            release_step.check_kind()
            release_step.check_pre()
            self.data.append(release_step.data)
            self.steps.append(release_step)
            running_data = release_step.output_data
            self.data.append(running_data)
            start = 1
        else:
            running_data = StepData.create(
                block=block, env=test, dependencies=self.dependencies, _visiting=_visiting,
            )
            self.data.append(running_data)

        for i, step_name in enumerate(self.recipe):
            if i < start:
                continue
            running_data.is_last = (i == len(self.recipe) - 1)

            step = context.steps[step_name](running_data)
            # The steps it follows in this recipe: a step that reports on how
            # the data was made (publish) reads their sources
            step.previous_steps = list(self.steps)
            logging.debug(
                "Elaborated step '%s' [%d/%d] for block '%s'",
                step_name, i + 1, len(self.recipe), block.name,
            )

            if not step.is_available():
                raise exceptions.BakeRuntimeError(
                    f"Step '{step_name}' requires a flow: "
                    f"set config.{step_name}.flow = \"<flow_name>\" in the manifest."
                )

            step.check_kind()
            step.check_pre()

            running_data = step.handed_on
            expected = step.produces or type(step.data)
            if not isinstance(running_data, expected):
                hook = getattr(step.flow, "output_data", None) if step.is_available() else None
                source = f"its flow's ('{step.flow.name}') output_data" if hook else "its output_data"
                raise exceptions.BakeInternalError(
                    f"Step '{step_name}' produces {expected.kind or 'StepData'} data, but "
                    f"{source} gives {type(running_data).__name__}."
                )
            self.steps.append(step)
            self.data.append(running_data)
