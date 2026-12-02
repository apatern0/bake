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

"""Manifest rule definitions

This module contains the design specification rules exposed to the manifest.
Type validation is performed automatically by Pydantic on instantiation.
Errors raise a BakeManifestError together with a meaningful error description.

All specs forbid unknown fields, so a misspelled argument in a manifest is
reported instead of being silently ignored.
"""

import functools
import inspect
import logging
from abc import abstractmethod
import os
from pathlib import Path
import re
from typing import Any, Callable, ClassVar, Optional

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from . import loader
from . import file_utils
from .context import context
from .exceptions import BakeManifestError
from .step import LibData, RegressionData, RtlData, StepData, SweepData, output_root


def load(path, /, **options):
    """Load the manifest in directory `path`. Its blocks belong to this
    manifest's project, unless it calls project() itself: `options` are
    then the values of that project's options, e.g.
    load("sub/svlib", tech="lf11")."""
    loader.load(path, options)


def project(name, /, **options):
    """Declare a project: its name, and its options with their defaults,
    all at once, first thing in its top manifest:

        project("si3",
                pixel_pitch=option(100, "Pixel pitch in um", choices=[100, 120, 150]),
                fast=False)

    config.proj is these options in the project's manifests (and in those
    they load, but for a manifest that declares a project of its own), and
    $BAKE_PROJ_<OPTION> in the flows of its blocks. The top project's are
    set on the command line (-o pixel_pitch=120), a loaded project's by the
    load() that loads it. A plain value declares an option without a
    description."""
    loader.declare_project(name, options)


def scratch_dir(name, /):
    """Claim directory `name` of the output directory for what is no
    design's, e.g. a cache that flows share across blocks:

        cache = scratch_dir("pdk_cache")

    The output directory holds one directory per design, named after it, so
    a name is claimed once: by a design or by one scratch_dir() call. A
    second claim is an error, whichever comes first. The ScratchDir returned
    gives the path when it is used (str(), open(), Path()): by then
    config.bake.output_dir has its final value. bake does not create it."""
    scope = loader.current()
    claim_scratch(name, "scratch_dir()", scope.line() if scope is not None else "")
    return ScratchDir(name)


class ScratchDir(os.PathLike):
    """A directory claimed by scratch_dir(): <output_dir>/<name>, or
    work/<name> in the top manifest's directory without
    config.bake.output_dir. Its path is taken when it is used."""

    def __init__(self, name: str):
        self.name = name

    @property
    def path(self) -> Path:
        return output_root(context.config.bake.manifest_dir) / self.name

    def __fspath__(self) -> str:
        return str(self.path)

    def __str__(self) -> str:
        return str(self.path)

    def __repr__(self) -> str:
        return f"ScratchDir({self.name!r})"


def claim_scratch(name, what: str, where: str) -> None:
    """Claim directory `name` of the output directory for `what` (as the
    error names it), declared at `where` (manifest:line, "" when unknown).
    Every design claims its name, scratch_dir() the rest: two claims of one
    directory are an error."""
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise BakeManifestError(
            f"{what}: {name!r} cannot name a directory of the output directory: "
            f"give one path component, without '/'.")
    owner = f"{what} at {where}" if where else what
    other = context.scratch_dirs.get(name)
    if other is not None:
        raise BakeManifestError(
            f"Directory '{name}' of the output directory is claimed twice: by {other} and by "
            f"{owner}. Each design's work goes in the directory named after it; rename one of them.")
    context.scratch_dirs[name] = owner


# A name of the HDL: a top's parameter, a cell. A Verilog simple identifier,
# which VHDL's basic identifiers are a subset of.
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
# What a parameter's value may be (a bool is an int to isinstance)
_PARAMETER_TYPES = (int, float, str)


# Argument normalisation shared by the specs. Manifest authors write a
# single file where a list is expected, and Path objects where strings are;
# both are accepted before validation.
def _as_list(value):
    if isinstance(value, (str, os.PathLike)):
        value = [value]
    if isinstance(value, (list, tuple)):
        return [str(v) if isinstance(v, os.PathLike) else v for v in value]
    return value


def _as_corner_dict(value):
    """{corner: [files]}, with a single file per corner accepted."""
    if isinstance(value, dict):
        return {corner: _as_list(files) for corner, files in value.items()}
    return value


def _resolve_layout_info(value: str, owner: str) -> str:
    """layout_info names one or more LEF files or OpenAccess directories,
    space-separated. Each is made absolute; one that does not exist is
    reported, since the implementation flow will not find it either."""
    resolved = []
    for token in os.path.expandvars(value).split():
        if Path(token).exists():
            resolved.append(file_utils.absolute_path(token))
        else:
            logging.warning("%s: layout_info '%s' does not exist", owner, token)
            resolved.append(token)
    return " ".join(resolved)


class FlowSpec(BaseModel):
    model_config = ConfigDict(validate_default=True, extra="forbid")
    manifest_function: ClassVar[str] = "flow"

    name: str = ""
    desc: str = ""
    corners: list = Field(default_factory=list)
    simulators: list = Field(default_factory=list)
    simulation_frameworks: list = Field(default_factory=list)
    run_cmd: str = "run.py"
    dir: str = ""
    # Defaults for the $BAKE_FLOW_OPT_<NAME> template variables the flow's
    # scripts reference; config.<step>.flow_options overrides them per project.
    tpl_defaults: dict = Field(default_factory=dict)
    # What the step hands on, as the flow extends or replaces it:
    # output_data(step, data) -> data, called while the recipe is elaborated
    # (Step.handed_on). The paths it adds under the step's output directory
    # are outputs of the step.
    output_data: Optional[Callable[[Any, Any], Any]] = None

    def model_post_init(self, __context: Any) -> None:
        # `dir` is relative to the manifest registering the flow (the cwd
        # while it loads) and defaults to flow/ next to it.
        self.dir = file_utils.absolute_path(self.dir or "flow")
        if self.name in context.flows:
            raise BakeManifestError(f"Redefinition of flow {self.name} detected")
        if not Path(self.dir).is_dir():
            raise BakeManifestError(f"Flow '{self.name}': directory {self.dir} does not exist")
        context.flows[self.name] = self
        logging.debug(
            "Registered flow '%s' (dir=%s, corners=%d, simulators=%s)",
            self.name, self.dir, len(self.corners), self.simulators or "any",
        )


class AbstractsSpec(BaseModel):
    """The files an implemented design is used through: a netlist to simulate
    it, and the abstracts (Liberty and SI per corner, LEF) to implement a
    design around it. Declared the same way for a cell library, lib(), and
    for an implemented block, macro(); only the role differs."""
    model_config = ConfigDict(validate_default=True, extra="forbid")

    netlist_files: list[str] = Field(default_factory=list)
    netlist_incdirs: list[str] = Field(default_factory=list)
    liberty_files: dict[str, list[str]] = Field(default_factory=dict)   # {corner: [files]}
    si_files: dict[str, list[str]] = Field(default_factory=dict)        # {corner: [files]}
    layout_info: str = ""

    _abstract_lists = field_validator("netlist_files", "netlist_incdirs", mode="before")(_as_list)
    _corner_dicts = field_validator("liberty_files", "si_files", mode="before")(_as_corner_dict)

    def _resolve_abstracts(self, owner: str) -> None:
        """Make the paths absolute; the cwd is the manifest's directory."""
        file_utils.resolve_file_list(self.netlist_files)
        file_utils.resolve_dir_list(self.netlist_incdirs)
        if self.layout_info:
            self.layout_info = _resolve_layout_info(self.layout_info, owner)
        for corner_dict in (self.liberty_files, self.si_files):
            for corner_files in corner_dict.values():
                file_utils.resolve_file_list(corner_files)


def _as_ties(value):
    """Tie cells as [(cell, output pin)], with a single pair accepted."""
    if isinstance(value, tuple) and len(value) == 2 and all(isinstance(v, str) for v in value):
        return [value]
    return value


class CellRoles(BaseModel):
    """What a cell library's cells are for, as far as a flow picks cells on
    its own: the cells it inserts (fillers, ties, the clock tree, the pad
    ring) rather than the ones a design instantiates. Cell names, in the
    order the library prefers them (fillers widest first). A role a library
    leaves empty is one it does not fill; a block's libraries together
    should cover what its flow needs."""
    model_config = ConfigDict(validate_default=True, extra="forbid")

    # Standard cells
    site:           str = ""                                 # placement site of the core rows
    filler:         list[str] = Field(default_factory=list)  # fill the gaps between cells
    decap:          list[str] = Field(default_factory=list)  # decoupling-capacitance fillers
    tap:            list[str] = Field(default_factory=list)  # well taps
    endcap:         list[str] = Field(default_factory=list)  # row ends
    tie_hi:         list[tuple[str, str]] = Field(default_factory=list)  # (cell, output pin)
    tie_lo:         list[tuple[str, str]] = Field(default_factory=list)  # (cell, output pin)
    antenna_diode:  list[str] = Field(default_factory=list)  # antenna repair
    clock_buffer:   list[str] = Field(default_factory=list)  # clock tree
    clock_inverter: list[str] = Field(default_factory=list)  # clock tree
    clock_gate:     list[str] = Field(default_factory=list)  # integrated clock gates
    delay:          list[str] = Field(default_factory=list)  # hold fixing
    dont_use:       list[str] = Field(default_factory=list)  # never picked by a tool
    # I/O pads: the signal pads are instantiated by the design, these are not
    io_site:        str = ""                                 # site of the pad ring
    io_corner_site: str = ""                                 # site of the ring's corners
    io_corner:      list[str] = Field(default_factory=list)  # corner cells
    io_filler:      list[str] = Field(default_factory=list)  # pad fillers, widest first
    io_ring_break:  list[str] = Field(default_factory=list)  # cut the pad ring's supply rails
    io_power:       list[str] = Field(default_factory=list)  # supply pads, power
    io_ground:      list[str] = Field(default_factory=list)  # supply pads, ground
    bond_pad:       list[str] = Field(default_factory=list)  # bond pads apart from the pad cells

    _lists = field_validator(
        "filler", "decap", "tap", "endcap", "antenna_diode", "clock_buffer", "clock_inverter",
        "clock_gate", "delay", "dont_use", "io_corner", "io_filler", "io_ring_break",
        "io_power", "io_ground", "bond_pad", mode="before")(_as_list)
    _ties = field_validator("tie_hi", "tie_lo", mode="before")(_as_ties)

    @classmethod
    def names(cls) -> list:
        """Every role, in declaration order."""
        return list(cls.model_fields.keys())

    def roles(self) -> dict:
        """{role: value} of the roles the library fills."""
        return {name: value for name, value in self if value}


class LibSpec(AbstractsSpec):
    """A cell library (standard cells, IO cells, a PDK's technology files):
    what blocks are mapped onto, named by libs=, vrf_libs= and
    config.bake.default_libs. Not a design: it has no top and is not a
    target; an implemented block of the project is a macro()."""
    manifest_function: ClassVar[str] = "lib"

    name: str = ""
    desc: str = ""
    # What its cells are for, to the flows that pick cells themselves
    cells: CellRoles = Field(default_factory=CellRoles)

    def model_post_init(self, __context: Any) -> None:
        if self.name in context.libs:
            raise BakeManifestError(f"Redefinition of library {self.name} detected")

        self._resolve_abstracts(f"Library '{self.name}'")

        context.libs[self.name] = self
        logging.debug(
            "Registered library '%s' (%d netlist files, %d liberty corners, %d SI corners)",
            self.name,
            len(self.netlist_files),
            len(self.liberty_files),
            len(self.si_files),
        )


def _named_libs(names: list[str], owner: str) -> list:
    """The cell libraries called `names`, for `owner`'s libs=."""
    libs = []
    for n in names:
        if n in context.libs:
            libs.append(context.libs[n])
        elif isinstance(context.blocks.get(n), MacroSpec):
            raise BakeManifestError(
                f"{owner}: libs= names '{n}', which is a macro(), not a cell library. "
                f"Include it instead: includes=[\"{n}\"]."
            )
        else:
            raise BakeManifestError(f"Library {n} not defined")
    return libs


class DesignSpec(BaseModel):
    """What a recipe runs on: a named design, registered in context.blocks.

    block() declares one in RTL and macro() an implemented block; a manifest
    may define other kinds of design by subclassing this (rdl2verilog's
    rdl() does).
    A subclass adds its own fields and says which StepData kind a recipe on
    it starts from (data_type) and how to build that data from its fields
    (to_data()). Includes, tests and the registration are common: every
    kind of design is a block to the command line and to includes.
    """
    model_config = ConfigDict(validate_default=True, extra="forbid")

    # The manifest function that declares this kind of design, for messages.
    manifest_function: ClassVar[str] = ""

    name: str = ""
    desc: str = ""
    includes: dict = Field(default_factory=dict)   # {block_name: recipe_str}
    dir: str = ""
    # The project of the manifest that declares it (context.Project).
    _project: Any = PrivateAttr(default=None)

    @field_validator("includes", mode="before")
    @classmethod
    def coerce_includes(cls, v):
        # Convenience: a plain list of block names is treated as {name: "rtl"}:
        # the included block's own data, whatever its kind. The dict form
        # allows specifying a recipe (e.g. {name: "tmr-impl"}).
        if isinstance(v, list):
            return {item: "rtl" for item in v}
        if not isinstance(v, dict):
            raise BakeManifestError("Block includes must be a list or a dict.")
        for dep_name, recipe in v.items():
            if not isinstance(recipe, str) or not recipe:
                raise BakeManifestError(
                    f"Include '{dep_name}': the recipe must be a non-empty string, e.g. \"rtl\" or \"impl\"."
                )
        return v

    @functools.cached_property
    def available_tests(self):
        return [t.name for t in context.find_test_by_target(self.name)]

    @property
    @abstractmethod
    def data_type(self) -> type[StepData]:
        """The kind of StepData a recipe on this design starts from."""

    @abstractmethod
    def to_data(self):
        """This design's own working state, of kind data_type (includes and
        test excluded; see StepData.create()), as copies: a step cannot
        alter the design."""

    @property
    def is_empty(self) -> bool:
        """Declares nothing to run a recipe on (such a block is not listed)."""
        return False

    @property
    def project(self) -> str:
        """The name of the project that declares the design ("" for an
        unnamed top project)."""
        return self._project.name if self._project is not None else ""

    def _resolve(self) -> None:
        """Check the kind's own fields and make its paths absolute; the cwd
        is the manifest's directory."""

    def _summary(self) -> str:
        """What the debug log says about the design once registered."""
        return f"{len(self.includes)} includes"

    def model_post_init(self, __context: Any) -> None:
        if self.name in context.blocks:
            raise BakeManifestError(f"Redefinition of block {self.name} detected")
        self.dir = str(Path.cwd())
        scope = loader.current()
        if scope is not None:
            scope.use(f"declares block '{self.name}'")
            self._project = scope.project
        self._resolve()
        # Its work goes in <output dir>/<name>: no other design or scratch_dir() may use it
        claim_scratch(self.name, f"{self.manifest_function or 'design'} '{self.name}'",
                      scope.line() if scope is not None else "")
        # Includes are checked once every manifest has loaded (context.validate())
        # and resolved when a recipe is elaborated, so a block may include one
        # that is defined later, and whether an included recipe has been run is
        # decided at run time.
        context.blocks[self.name] = self
        logging.debug("Registered %s block '%s' (%s)", self.data_type.kind, self.name, self._summary())


class BlockSpec(DesignSpec):
    """A design in RTL."""
    manifest_function: ClassVar[str] = "block"

    # RTL step
    top: str = ""
    # Overrides of the top's parameters where a recipe on this block
    # elaborates it, and the name of the design its implementation writes
    # ("" for the top)
    parameters: dict[str, Any] = Field(default_factory=dict)
    cell: str = ""
    rtl_files: list[str] = Field(default_factory=list)
    rtl_incdirs: list[str] = Field(default_factory=list)

    # Pipeline step files
    sdc_files: list[str] = Field(default_factory=list)                  # design constraints
    vcd_files: dict[str, list[str]] = Field(default_factory=dict)       # value change dump {corner: [files]}
    saif_files: dict[str, list[str]] = Field(default_factory=dict)      # switching activity {corner: [files]}

    # PDK cell library dependencies (LibSpec names)
    libs: list[str] = Field(default_factory=list)

    # The recipe that builds it where a release of it is included and none
    # is selected (default: config.release.recipe)
    release_recipe: str = ""

    _lists = field_validator("rtl_files", "rtl_incdirs", "sdc_files", "libs", mode="before")(_as_list)

    # What an implemented block declares; block() takes RTL only.
    _MACRO_FIELDS: ClassVar[tuple] = tuple(AbstractsSpec.model_fields)

    @model_validator(mode="before")
    @classmethod
    def reject_removed_fields(cls, values):
        if not isinstance(values, dict):
            return values
        if "skip_on_include_errors" in values:
            raise BakeManifestError(
                "skip_on_include_errors has been removed: includes are resolved when a "
                "recipe runs and dependencies are built on demand. Remove the argument."
            )
        macro_fields = [f for f in cls._MACRO_FIELDS if f in values]
        if macro_fields:
            raise BakeManifestError(
                f"Block '{values.get('name', '')}': {', '.join(macro_fields)} "
                f"{'is' if len(macro_fields) == 1 else 'are'} not a block() argument: block() "
                f"declares RTL. Declare an implemented block with macro() and include it."
            )
        return values

    @field_validator("parameters", mode="before")
    @classmethod
    def check_parameters(cls, v):
        if not isinstance(v, dict):
            raise BakeManifestError(
                f"parameters= takes a dict of the top's parameters, {{name: value}}, not {type(v).__name__}.")
        for name, value in v.items():
            if not isinstance(name, str) or not _IDENTIFIER.match(name):
                raise BakeManifestError(f"parameters=: {name!r} is not a parameter name (an HDL identifier).")
            if not isinstance(value, _PARAMETER_TYPES):
                raise BakeManifestError(
                    f"parameters=: parameter {name} is {value!r}; a value is an int, a bool, a float "
                    f"or a str.")
        return v

    @field_validator("cell", mode="after")
    @classmethod
    def check_cell(cls, v):
        if v and not _IDENTIFIER.match(v):
            raise BakeManifestError(
                f"cell=: {v!r} cannot name a design: give an HDL identifier (letters, digits, _ and $, "
                f"not starting with a digit or $).")
        return v

    @field_validator("vcd_files", "saif_files", mode="before")
    @classmethod
    def coerce_activity_files(cls, v):
        # Convenience: a file or a list of files, with no corner, is the
        # "default" corner.
        if isinstance(v, (str, os.PathLike, list, tuple)):
            v = {"default": v}
        return _as_corner_dict(v)

    @functools.cached_property
    def resolved_libs(self):
        return _named_libs(self.libs, f"Block '{self.name}'")

    @property
    def is_empty(self) -> bool:
        return not (self.rtl_files or self.includes)

    @property
    def data_type(self) -> type[StepData]:
        return RtlData

    def to_data(self):
        return RtlData(
            block=self.name, block_dir=self.dir, top=self.top,
            top_parameters=dict(self.parameters), cell=self.cell,
            rtl_files=list(self.rtl_files),
            rtl_incdirs=list(self.rtl_incdirs),
            libs=StepData._block_libs(self),
            sdc_files=list(self.sdc_files),
            vcd_files={k: list(v) for k, v in self.vcd_files.items()},
            saif_files={k: list(v) for k, v in self.saif_files.items()},
        )

    def _resolve(self) -> None:
        given = [arg for arg in ("parameters", "cell") if getattr(self, arg)]
        if given and not self.top:
            raise BakeManifestError(
                f"Block '{self.name}': {' and '.join(given)} {'needs' if len(given) == 1 else 'need'} "
                f"top=, the module {'they apply' if len(given) > 1 else 'it applies'} to.")
        file_utils.resolve_file_list(self.rtl_files)
        file_utils.resolve_dir_list(self.rtl_incdirs)
        file_utils.resolve_file_list(self.sdc_files)
        for corner_dict in (self.vcd_files, self.saif_files):
            for corner_files in corner_dict.values():
                file_utils.resolve_file_list(corner_files)

    def _summary(self) -> str:
        top = self.top or "<none>"
        if self.parameters:
            top += "(" + ", ".join(f"{k}={v!r}" for k, v in self.parameters.items()) + ")"
        if self.cell:
            top += f", cell={self.cell}"
        return f"top={top}, {len(self.rtl_files)} RTL files, {len(self.includes)} includes"


class MacroSpec(DesignSpec, AbstractsSpec):
    """An implemented block (a hard macro): declared by its netlist and
    abstracts, like a lib(), but a design. A recipe on it starts from lib
    data, so vrf simulates its netlist; an RTL block including it gets it as
    a macro, which impl places from its abstracts."""
    manifest_function: ClassVar[str] = "macro"

    top: str = ""
    # The cell libraries its netlist is mapped to (LibSpec names)
    libs: list[str] = Field(default_factory=list)
    # Its layout (GDS, OASIS) and its netlists for LVS (CDL, SPICE), which a
    # parent's sign-off needs and a flow may read ($BAKE_MACRO_STREAM_FILES,
    # $BAKE_MACRO_LVS_FILES)
    stream_files: list[str] = Field(default_factory=list)
    lvs_files: list[str] = Field(default_factory=list)

    _lists = field_validator("libs", "stream_files", "lvs_files", mode="before")(_as_list)

    @functools.cached_property
    def resolved_libs(self):
        return _named_libs(self.libs, f"Macro '{self.name}'")

    @property
    def is_empty(self) -> bool:
        return not (self.netlist_files or self.layout_info or self.liberty_files or self.includes)

    @property
    def data_type(self) -> type[StepData]:
        return LibData

    def to_data(self):
        return LibData(
            block=self.name, block_dir=self.dir, top=self.top,
            netlist_files=list(self.netlist_files),
            netlist_incdirs=list(self.netlist_incdirs),
            liberty_files={k: list(v) for k, v in self.liberty_files.items()},
            si_files={k: list(v) for k, v in self.si_files.items()},
            layout_info=self.layout_info,
            stream_files=list(self.stream_files),
            lvs_files=list(self.lvs_files),
            libs=StepData._block_libs(self),
        )

    def _resolve(self) -> None:
        self._resolve_abstracts(f"Macro '{self.name}'")
        file_utils.resolve_file_list(self.stream_files)
        file_utils.resolve_file_list(self.lvs_files)

    def _summary(self) -> str:
        return (f"top={self.top or '<none>'}, {len(self.netlist_files)} netlist files, "
                f"{len(self.liberty_files)} liberty corners")


class ExternalSpec(DesignSpec):
    """A block that only exists as releases, made outside the project (an
    analog block, say): included with a recipe starting with `release`, and
    config.release.use selects which release. `bake <block> publish` makes
    a release of the files its source file (an INI file, relative to the
    manifest) names."""
    manifest_function: ClassVar[str] = "external"

    top: str = ""
    source: str = ""  # the INI file its makers fill in (bake/release_source.py)

    @field_validator("includes", mode="after")
    @classmethod
    def no_includes(cls, v):
        if v:
            raise BakeManifestError("external(): an external block includes nothing; its releases hold it whole.")
        return v

    @property
    def data_type(self) -> type[StepData]:
        return LibData

    def to_data(self):
        # Never built: a recipe on it starts from one of its releases
        return LibData(block=self.name, block_dir=self.dir, top=self.top)

    def _summary(self) -> str:
        return f"top={self.top or '<none>'}, releases only" + (f", source={self.source}" if self.source else "")


class VariantSpec(DesignSpec):
    """A copy of a block with releases of its own: everything the block
    declares (includes, files, tests, flow copies, per-block settings that
    flows key on its name) but its work directory, under its own name
    <block>@<variant>, and the releases its release includes resolve to,
    which take precedence over config.release.use for everything built
    under it. Declared with variant()."""
    manifest_function: ClassVar[str] = "variant"

    base: str = ""
    variant: str = ""
    release: dict = Field(default_factory=dict)   # {block: version}

    @model_validator(mode="before")
    @classmethod
    def name_from_base(cls, values):
        if isinstance(values, dict) and not values.get("name"):
            base, variant = values.get("base", ""), values.get("variant", "")
            if not base or not variant:
                raise BakeManifestError("variant(): give the block it copies and the variant's name, "
                                        "e.g. variant(\"core\", \"tapeout1\", release={...}).")
            if not re.match(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$", variant):
                raise BakeManifestError(f"variant(): the name {variant!r} takes letters, digits and _ . -.")
            values = {**values, "name": f"{base}@{variant}"}
        return values

    @property
    def base_spec(self) -> DesignSpec:
        spec = context.blocks.get(self.base)
        if spec is None:
            raise BakeManifestError(f"Variant '{self.name}' copies block '{self.base}', which is not declared.")
        return spec

    def adopt_base(self) -> None:
        """Take the base's includes, once every manifest has loaded (the base
        may be declared after the variant)."""
        base = self.base_spec
        if base.manifest_function in ("variant", "external"):
            what = "a variant" if base.manifest_function == "variant" else "external"
            raise BakeManifestError(
                f"Variant '{self.name}': '{self.base}' is {what}; a variant copies a block that is built."
            )
        self.includes = dict(base.includes)

    @property
    def data_type(self) -> type[StepData]:
        spec = context.blocks.get(self.base)
        return spec.data_type if spec is not None else StepData

    @property
    def release_recipe(self) -> str:
        return getattr(self.base_spec, "release_recipe", "")

    @property
    def top(self) -> str:
        return getattr(self.base_spec, "top", "")

    @functools.cached_property
    def available_tests(self):
        return [t.name for t in context.find_test_by_target(self.base)]

    def to_data(self):
        data = self.base_spec.to_data()
        data.block = self.name
        data.base_block = self.base
        return data

    def _summary(self) -> str:
        return f"variant of {self.base}, releases {self.release or '{}'}"


# A command-line override, as -o takes it: [section.]attribute[.key]=value
_OPTION = re.compile(r"^(?:[A-Za-z0-9_]+\.)?[A-Za-z0-9_]+(?:\.[A-Za-z0-9_@.-]+)?=.*$")


class RegressionSpec(DesignSpec):
    """A regression: tests of a block, each run a number of times with random
    seeds or once per given seed, through the recipe that simulates them.
    `bake <name> regression` runs it; including other regressions adds their
    runs to it."""
    manifest_function: ClassVar[str] = "regression"

    target: str = ""                                                  # the block whose tests run
    tests: dict[str, int | list[int]] = Field(default_factory=dict)  # {test: runs | [seeds]}
    recipe: str = "vrf"                                               # what each run executes, ending with vrf
    options: list[str] = Field(default_factory=list)                 # -o overrides for every run

    _lists = field_validator("options", mode="before")(_as_list)

    @field_validator("tests", mode="before")
    @classmethod
    def coerce_tests(cls, v):
        # Convenience: a test, or a list of tests, runs once each.
        if isinstance(v, str):
            v = [v]
        if isinstance(v, (list, tuple)):
            return {name: 1 for name in v}
        return v

    @property
    def is_empty(self) -> bool:
        return not (self.tests or self.includes)

    @property
    def data_type(self) -> type[StepData]:
        return RegressionData

    def _resolve(self) -> None:
        owner = f"Regression '{self.name}'"
        if self.tests and not self.target:
            raise BakeManifestError(f"{owner}: tests= needs target=, the block the tests belong to.")
        for name, runs in self.tests.items():
            if isinstance(runs, list) and not runs:
                raise BakeManifestError(f"{owner}: test '{name}' has an empty list of seeds.")
            if isinstance(runs, list) and any(seed < 0 for seed in runs):
                raise BakeManifestError(f"{owner}: test '{name}': a seed cannot be negative.")
            if isinstance(runs, int) and runs < 1:
                raise BakeManifestError(f"{owner}: test '{name}' runs {runs} times; give at least 1.")
        for option in self.options:
            if not _OPTION.match(option):
                raise BakeManifestError(
                    f"{owner}: option '{option}' is not of the form [section.]attribute=value, "
                    f"as -o takes it (e.g. width=16 or vrf.runtime_options=+VERBOSE)."
                )

    def to_data(self):
        """The runs, checked against what the manifests declare: called when a
        recipe is elaborated, once every manifest has loaded."""
        owner = f"Regression '{self.name}'"
        steps = self.recipe.split("-")
        unknown = [s for s in steps if s not in context.steps]
        if unknown:
            raise BakeManifestError(f"{owner}: recipe '{self.recipe}' names unknown step '{unknown[0]}'.")
        if steps[-1] != "vrf":
            raise BakeManifestError(
                f"{owner}: recipe '{self.recipe}' must end with vrf, the step that runs a test."
            )
        if self.tests and self.target not in context.blocks:
            raise BakeManifestError(f"{owner}: target '{self.target}' is not a block.")
        missing = [t for t in self.tests if not context.test_exists(t, self.target)]
        if missing:
            raise BakeManifestError(
                f"{owner}: block '{self.target}' has no test {', '.join(repr(t) for t in missing)}."
            )
        runs = [
            {"block": self.target, "test": name, "recipe": self.recipe,
             "seeds": list(runs) if isinstance(runs, list) else [None] * runs,
             "options": list(self.options)}
            for name, runs in self.tests.items()
        ]
        return RegressionData(block=self.name, block_dir=self.dir, runs=runs, options=list(self.options))

    def _summary(self) -> str:
        return f"target={self.target or '<none>'}, {len(self.tests)} tests, {len(self.includes)} includes"


# A variant's name is the name of its run directory.
_VARIANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class SweepSpec(DesignSpec):
    """A sweep: one block's recipe run once per variant, each variant a set of
    -o overrides, in a directory of its own, to compare the variants.
    `bake <name> sweep` runs it and keeps a report of the runs."""
    manifest_function: ClassVar[str] = "sweep"

    target: str = ""                                                 # the block the recipe runs on
    recipe: str = ""                                                 # what each variant runs, e.g. impl
    options: list[str] = Field(default_factory=list)                 # -o overrides of every variant
    variants: dict[str, list[str]] = Field(default_factory=dict)     # {name: [-o overrides]}

    _lists = field_validator("options", mode="before")(_as_list)

    @field_validator("variants", mode="before")
    @classmethod
    def coerce_variants(cls, v):
        # Convenience: a variant given as one option string.
        if not isinstance(v, dict):
            raise BakeManifestError(
                "sweep(): variants= takes a dict of variant names to their -o options, "
                "e.g. variants={\"fast\": [\"fast=true\"], \"slow\": []}."
            )
        return {name: [opts] if isinstance(opts, str) else opts for name, opts in v.items()}

    @property
    def is_empty(self) -> bool:
        return not self.variants

    @property
    def data_type(self) -> type[StepData]:
        return SweepData

    def _resolve(self) -> None:
        owner = f"Sweep '{self.name}'"
        if self.includes:
            raise BakeManifestError(f"{owner}: a sweep includes nothing; list its variants in variants=.")
        if not self.target:
            raise BakeManifestError(f"{owner}: target= names the block whose recipe the variants run.")
        if not self.recipe:
            raise BakeManifestError(f"{owner}: recipe= names what each variant runs, e.g. recipe=\"impl\".")
        if not self.variants:
            raise BakeManifestError(f"{owner}: variants= is empty; give it at least one variant.")
        for name in self.variants:
            if not _VARIANT.match(name):
                raise BakeManifestError(
                    f"{owner}: variant '{name}' needs a name of letters, digits, '_', '.' and '-', "
                    f"starting with a letter or a digit: it names the variant's run directory."
                )
        for where, options in [("options=", self.options)] + [
                (f"variant '{name}'", opts) for name, opts in self.variants.items()]:
            for option in options:
                if not isinstance(option, str) or not _OPTION.match(option):
                    raise BakeManifestError(
                        f"{owner}: {where}: '{option}' is not of the form [section.]attribute=value, "
                        f"as -o takes it (e.g. width=16 or vrf.seed=1)."
                    )

    def to_data(self):
        """The runs, checked against what the manifests declare: called when a
        recipe is elaborated, once every manifest has loaded."""
        owner = f"Sweep '{self.name}'"
        steps = self.recipe.split("-")
        unknown = [s for s in steps if s not in context.steps]
        if unknown:
            raise BakeManifestError(f"{owner}: recipe '{self.recipe}' names unknown step '{unknown[0]}'.")
        if self.target not in context.blocks:
            raise BakeManifestError(f"{owner}: target '{self.target}' is not a block.")
        target = context.blocks[self.target]
        if isinstance(target, (SweepSpec, RegressionSpec)):
            raise BakeManifestError(
                f"{owner}: target '{self.target}' is a {target.manifest_function}(); a sweep runs a "
                f"block's recipe."
            )
        runs = [{"name": name, "block": self.target, "recipe": self.recipe,
                 "options": list(self.options) + list(options), "variant_options": list(options)}
                for name, options in self.variants.items()]
        return SweepData(block=self.name, block_dir=self.dir, runs=runs, desc=self.desc,
                         options=list(self.options))

    def _summary(self) -> str:
        return f"target={self.target}, recipe={self.recipe}, {len(self.variants)} variants"


class EnvSpec(BaseModel):
    model_config = ConfigDict(validate_default=True, extra="forbid")
    manifest_function: ClassVar[str] = "env"

    name: str = ""
    desc: str = ""
    includes: list[str] = Field(default_factory=list)
    target: str = ""
    vrf_top: str = ""
    vrf_files: list[str] = Field(default_factory=list)
    vrf_incdirs: list[str] = Field(default_factory=list)
    vrf_libs: list[str] = Field(default_factory=list)
    vrf_options: dict = Field(default_factory=dict)
    # Simulator-specific options for running the simulation only (plusargs,
    # say): a flow that builds once and runs many tests leaves them out of
    # the build, so tests differing only in these share it.
    vrf_runtime_options: dict = Field(default_factory=dict)
    vrf_defines: list[str] = Field(default_factory=list)

    _lists = field_validator("includes", "vrf_files", "vrf_incdirs", "vrf_libs", "vrf_defines",
                             "vrf_outputs", mode="before")(_as_list)
    vrf_framework: str = ""
    vrf_framework_top: str = ""
    default_sim: str = ""
    # Pass/fail criteria on the simulation log, besides the exit code: a
    # line matching vrf_fail_regex fails the test; with vrf_pass_regex set,
    # so does a log with no line matching it.
    vrf_pass_regex: str = ""
    vrf_fail_regex: str = ""
    # Files the test writes in its work directory, such as an activity dump.
    # The step then has outputs: it is skipped when they are up to date, fails
    # when one is missing, and hands them to the next steps of the recipe.
    vrf_outputs: list[str] = Field(default_factory=list)
    is_test: bool = False

    @functools.cached_property
    def resolved_libs(self):
        libs = []
        for n in self.vrf_libs:
            if n in context.libs:
                spec = context.libs[n]
            elif n in context.blocks:
                spec = context.blocks[n]
                if not isinstance(spec, MacroSpec):
                    raise BakeManifestError(
                        f"vrf_libs: '{n}' is a block of kind {spec.data_type.kind}, not a library. "
                        f"Name a lib() or a macro()."
                    )
            else:
                raise BakeManifestError(f"Library {n} not defined")
            libs.append(spec)
        return libs

    def _inherit_target(self) -> None:
        """Fill in `target` from the first included environment that has one.

        Environments are registered before the tests that include them, so a
        depth-first walk over `includes` sees every ancestor."""
        if self.target:
            return
        for dep_name in self.includes:
            dep = context.envs.get(dep_name)
            if dep is not None and dep.target:
                self.target = dep.target
                logging.debug(
                    "'%s' inherits target '%s' from environment '%s'",
                    self.name, dep.target, dep_name,
                )
                return

    def model_post_init(self, __context: Any) -> None:
        file_utils.resolve_file_list(self.vrf_files)
        file_utils.resolve_dir_list(self.vrf_incdirs)
        self._inherit_target()

        if self.is_test:
            if context.test_exists(self.name, self.target):
                raise BakeManifestError(
                    f"Redefinition of test {self.name} for block {self.target} detected"
                )
            context.tests.append(self)
            logging.debug(
                "Registered test '%s' for target '%s' (%d vrf files, framework=%s)",
                self.name, self.target, len(self.vrf_files), self.vrf_framework or "none",
            )
        else:
            if self.name in context.envs:
                raise BakeManifestError(f"Redefinition of environment {self.name} detected")
            context.envs[self.name] = self
            logging.debug(
                "Registered environment '%s' (%d vrf files, %d includes)",
                self.name, len(self.vrf_files), len(self.includes),
            )


class TestSpec(EnvSpec):
    manifest_function: ClassVar[str] = "test"
    is_test: bool = True


def spec_class(name: str):
    """The spec class called `name` (a pydantic error's title), specs that
    manifests define (DesignSpec subclasses) included; None if there is none."""
    todo: list = [FlowSpec, LibSpec, DesignSpec, EnvSpec]
    while todo:
        cls = todo.pop()
        if cls.__name__ == name:
            return cls
        todo.extend(cls.__subclasses__())
    return None


flow  = FlowSpec
lib   = LibSpec    # PDK cell libraries
block = BlockSpec  # user design blocks, in RTL
macro = MacroSpec  # implemented blocks (hard macros)
external = ExternalSpec  # blocks that only exist as releases


def variant(base: str, name: str, release: dict | None = None, desc: str = ""):
    """A copy of block `base` named <base>@<name>, whose release includes
    resolve to `release` ({block: version}) before config.release.use."""
    return VariantSpec(base=base, variant=name, release=dict(release or {}), desc=desc)
regression = RegressionSpec  # tests run many times, with their seeds
sweep = SweepSpec  # a block's recipe run once per variant of its options


def target(**kwargs):
    """Deprecated alias of block(), from tmake; to be removed in a future major release."""
    caller = inspect.stack()[1]
    where = f"{loader.display_path(caller.filename)}:{caller.lineno}"
    logging.warning("%s: target() is deprecated and will be removed in a future major release; use block()", where)
    return BlockSpec(**kwargs)
env   = EnvSpec
test  = TestSpec

