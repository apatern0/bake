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

"""The built-in sta flow: an implemented block in OpenSTA, on its netlist and
parasitics, or a top in RTL and the implemented blocks it includes.

1. For a top only, Yosys elaborates it, its blocks being black boxes, and
   flattens it (top.v, top.json): the wiring, whose cells are the blocks. A
   top with logic of its own is refused: its cells have no netlist yet.
2. For a top only, the blocks' SPEF files become one for each corner,
   top.<corner>.spef.gz, under the instances' names. A wire that leaves a
   block goes on in the next one: its parts are joined at the block's ports
   into a single net, with the capacitance config.sta.net_caps estimates for
   the wire between them. (OpenSTA annotates a SPEF file per instance too, but
   keeps then only the driver's part of such a net.)
3. OpenSTA times each corner in a process of its own (corner.tcl). A coupling
   capacitance counts as one to ground: there is no crosstalk analysis.
4. Its reports become sta.json and summary.json.

It fails when a tool does, and when a corner has no setup or no hold path to
check. Failing timing is a result: the status in summary.json. Standard
library only."""

import concurrent.futures
import fnmatch
import gzip
import json
import os
import re
import shutil
import subprocess
import sys

with open(os.environ["BAKE_VARS"], encoding="utf-8") as _f:
    V = json.load(_f)

CORNERS = V["BAKE_STA_CORNERS"]
BLOCKS = {b["cell"]: b for b in V["BAKE_STA_BLOCKS"]}
# The top's RTL; none when the design is an implemented block, the one of BLOCKS
TOP_RTL = V["BAKE_DESIGN_VERILOG_FILES"]
SUMMARY = os.path.join(V["BAKE_STA_WORKDIR"], "summary.json")


class FlowError(Exception):
    """What stops the flow; its message says what to do."""


def log(message: str) -> None:
    print(f"[sta] {message}", flush=True)


def write_json(path: str, content: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(content, f, indent=2)


def open_text(path: str):
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def run_tool(command: list, name: str) -> None:
    """Run a tool with its output in logs/<name>.log; fail on a nonzero exit."""
    path = os.path.join("logs", f"{name}.log")
    with open(path, "w", encoding="utf-8") as out:
        code = subprocess.run(command, stdout=out, stderr=subprocess.STDOUT, check=False).returncode
    if code:
        with open(path, encoding="utf-8", errors="replace") as f:
            errors = [line.strip() for line in f if re.match(r"\s*error\b", line, re.I)]
        raise FlowError(f"{command[0]} exited with {code}{': ' + errors[0] if errors else ''} ({path})")


# ---------------------------------------------------------------------------
# The top's wiring
# ---------------------------------------------------------------------------


def check_inputs() -> None:
    for tool in ("yosys", "sta") if TOP_RTL else ("sta",):
        if shutil.which(tool) is None:
            raise FlowError(f"{tool} is not on PATH")
    for block in BLOCKS.values():
        for corner in CORNERS:
            if not os.path.isfile(block["parasitics"][corner]):
                raise FlowError(f"block {block['block']} has no parasitics for corner {corner}: its impl flow "
                                f"did not write {block['parasitics'][corner]}")
    for sdc in V["BAKE_SDC_FILES"]:
        if not os.path.isfile(sdc):
            raise FlowError(f"no constraints: {sdc} does not exist (for an implemented block, its impl flow "
                            f"writes them)")
    # Read into one design, a module two netlists define would be the last
    # one read, for both blocks
    owner: dict = {}
    for block in BLOCKS.values():
        with open_text(block["netlist"]) as f:
            modules = re.findall(r"^\s*module\s+(\\\S+|[A-Za-z_][\w$]*)", f.read(), re.M)
        for module in modules:
            if owner.setdefault(module, block["block"]) != block["block"]:
                raise FlowError(f"module {module} is in the netlists of both {owner[module]} and {block['block']}: "
                                f"have their implementation prefix the names of their modules")


def yosys_value(value) -> str:
    """A parameter's value as chparam takes it."""
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, str):
        return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')
    return str(value)


def elaborate() -> dict:
    """The flat top, as Yosys's JSON describes its module, with the port bits
    of each block: {"ports", "cells", "netnames", "blocks": {cell: ports}}."""
    top = V["BAKE_TOP"]
    include = " ".join(f'"-I{d}"' for d in V["BAKE_INCLUDE_DIRS"])
    lines = [f'read_liberty -lib -nooverwrite -ignore_miss_func "{f}"' for f in V["BAKE_STA_LIBERTY"][CORNERS[0]]]
    lines += [f'read_verilog -lib "{b["netlist"]}"' for b in BLOCKS.values()]
    lines += [f'read_verilog -sv {include} "{f}"' for f in TOP_RTL]
    lines += [f"chparam -set {name} {yosys_value(value)} {top}" for name, value in V["BAKE_TOP_PARAMETERS"].items()]
    lines += [f"hierarchy -check -top {top}", "proc", "flatten", "opt_clean",
              "write_verilog -noattr -noexpr -nohex -nodec top.v", "write_json top.json"]
    with open("elaborate.ys", "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    run_tool(["yosys", "-s", "elaborate.ys"], "yosys")
    with open("top.json", encoding="utf-8") as f:
        modules = json.load(f)["modules"]
    design = modules[top]
    logic = sorted({c["type"] for c in design["cells"].values() if c["type"].startswith("$")})
    if logic:
        raise FlowError(f"the top {top} has logic of its own ({', '.join(logic)}), which has no netlist: "
                        f"move it into a block that is implemented")
    if not any(c["type"] in BLOCKS for c in design["cells"].values()):
        raise FlowError(f"the top {top} instantiates none of the blocks {', '.join(BLOCKS)}")
    design["blocks"] = {cell: modules[cell]["ports"] for cell in BLOCKS}
    return design


def bit_names(name: str, port: dict) -> list:
    """The names of the bits of a port or a net, as Yosys's JSON lists them."""
    width, offset = len(port["bits"]), port.get("offset", 0)
    if width == 1 and not offset:
        return [name]
    indices = range(offset, offset + width)
    return [f"{name}[{i}]" for i in (reversed(indices) if port.get("upto") else indices)]


# ---------------------------------------------------------------------------
# SPEF
# ---------------------------------------------------------------------------

UNITS = {"*C_UNIT": {"FF": 1e-3, "PF": 1.0}, "*R_UNIT": {"OHM": 1.0, "KOHM": 1e3}}


def spef_escape(name: str) -> str:
    return re.sub(r"([^A-Za-z0-9_])", r"\\\1", name)


def spef_bit(name: str) -> str:
    """A bit of a net of the top: its index is not part of the name."""
    found = re.match(r"(.*?)(\[\d+\])?$", name, re.S)
    assert found is not None
    return spef_escape(found.group(1)) + (found.group(2) or "")


def unescape(name: str) -> str:
    return re.sub(r"\\(.)", r"\1", name)


def number(text: str) -> float:
    """A value, the typical one of a min:typ:max triplet."""
    values = text.split(":")
    return float(values[len(values) // 2])


class Net:
    """A *D_NET: conns [(node, direction, is a port)], caps [(node, pF)] and
    ress [(node, node, ohm)]."""

    def __init__(self, name: str):
        self.name = name
        self.conns: list = []
        self.caps: list = []
        self.ress: list = []

    @property
    def ports(self) -> list:
        return [node for node, _, is_port in self.conns if is_port]

    def ground(self, couplings: list) -> None:
        """Take each coupling (node, node, pF) to ground, at the node of the
        two that is this net's: the first, as a rule."""
        own = {node for node, _, _ in self.conns} | {n for a, b, _ in self.ress for n in (a, b)}
        self.caps += [(b if b in own and a not in own else a, cap) for a, b, cap in couplings]


def read_spef(path: str) -> list:
    """The nets of a SPEF file, names in full (*NAME_MAP), in pF and ohm, with
    / between levels and : before a pin."""
    # pylint: disable=too-many-branches
    names: dict = {}
    nets: list = []
    scale = {"*C_UNIT": 1.0, "*R_UNIT": 1.0}
    divider, delimiter = "/", ":"
    net, section = None, ""
    couplings: list = []

    def full(token: str) -> str:
        """A name or a node, with the separators this flow writes."""
        if token.startswith("*"):
            index = re.match(r"\*\d+", token)
            if index is None or index.group(0) not in names:
                raise FlowError(f"{path}: {token} is not in its *NAME_MAP")
            head, tail = names[index.group(0)], token[index.end():]
        else:
            head, tail = token, ""
            cut = re.match(r"(.*[^\\])" + re.escape(delimiter) + r"(.*)$", token)
            if cut:
                head, tail = cut.group(1), delimiter + cut.group(2)
        if divider != "/":
            head = re.sub(r"(?<!\\)" + re.escape(divider), "/", head)
        return head + (":" + tail[1:] if tail else "")

    with open_text(path) as spef:
        for line in spef:
            words = line.split("//")[0].split()
            if not words:
                continue
            key = words[0]
            if section == "*NAME_MAP" and len(words) == 2 and re.match(r"\*\d+$", key):
                names[key] = words[1]
            elif key in UNITS:
                unit = UNITS[key].get(words[2].upper())
                if unit is None:
                    raise FlowError(f"{path}: cannot read {line.strip()}")
                scale[key] = float(words[1]) * unit
            elif key == "*DIVIDER":
                divider = words[1]
            elif key == "*DELIMITER":
                delimiter = words[1]
            elif key == "*R_NET":
                raise FlowError(f"{path}: reduced nets (*R_NET) are not supported: write detailed ones (*D_NET)")
            elif key == "*D_NET":
                net = Net(full(words[1]))
                nets.append(net)
            elif key == "*END":
                if net is not None:
                    net.ground(couplings)
                net, section, couplings = None, "", []
            elif key in ("*NAME_MAP", "*PORTS", "*CONN", "*CAP", "*RES", "*INDUC"):
                section = key
            elif net is None:
                continue
            elif section == "*CONN" and key in ("*P", "*I"):
                net.conns.append((full(words[1]), words[2], key == "*P"))
            elif section == "*CAP" and len(words) == 3:
                net.caps.append((full(words[1]), number(words[2]) * scale["*C_UNIT"]))
            elif section == "*CAP" and len(words) == 4:
                couplings.append((full(words[1]), full(words[2]), number(words[3]) * scale["*C_UNIT"]))
            elif section == "*RES" and len(words) == 4:
                net.ress.append((full(words[1]), full(words[2]), number(words[3]) * scale["*R_UNIT"]))
    return nets


def write_net(out, name: str, conns: list, caps: list, ress: list) -> None:
    out.write(f"*D_NET {name} {sum(c for _, c in caps):g}\n*CONN\n")
    out.writelines(f"{'*P' if is_port else '*I'} {node} {direction}\n" for node, direction, is_port in conns)
    out.write("*CAP\n")
    out.writelines(f"{i} {node} {cap:g}\n" for i, (node, cap) in enumerate(caps, 1))
    out.write("*RES\n")
    out.writelines(f"{i} {a} {b} {res:g}\n" for i, (a, b, res) in enumerate(ress, 1))
    out.write("*END\n\n")


class Joined:
    """A net of the top with the wires of the blocks on it. The top's own part
    is a node per net bit of the top, which the ports of the blocks on that
    bit are."""

    JOINT = 1e-3    # ohm, from the top's node to a pin or a port of the top on it

    def __init__(self, name: str):
        self.name = name
        self.nodes: dict = {}
        self.conns: list = []
        self.caps: list = []
        self.ress: list = []

    def node(self, key) -> str:
        """The internal node that stands for key."""
        return self.nodes.setdefault(key, f"{self.name}:{len(self.nodes) + 1}")

    def attach(self, pin: str, direction: str, is_port: bool, bit: int) -> None:
        self.conns.append((pin, direction, is_port))
        self.ress.append((pin, self.node(bit), self.JOINT))

    def add(self, instance: str, net: Net, bits: dict) -> None:
        """A block's net: its pins keep their names under the instance, its
        ports become the top's nodes, its internal nodes new ones."""
        pins = {node for node, _, is_port in net.conns if not is_port}

        def rename(node: str) -> str:
            if node in pins:
                return f"{instance}/{node}"
            return self.node(bits.get(unescape(node), (instance, node)))

        self.conns += [(rename(node), direction, False) for node, direction, is_port in net.conns if not is_port]
        self.caps += [(rename(node), cap) for node, cap in net.caps]
        self.ress += [(rename(a), rename(b), res) for a, b, res in net.ress]


def estimated_cap(net_caps: dict, cell: str, pin: str) -> float:
    """What net_caps gives a pin: the largest of the patterns that match it."""
    caps = [0.0]
    for pattern, cap in net_caps.items():
        cell_pattern, _, pin_pattern = pattern.partition(":")
        if fnmatch.fnmatchcase(cell, cell_pattern) and fnmatch.fnmatchcase(pin, pin_pattern):
            caps.append(float(cap))
    return max(caps)


def write_top_spef(path: str, design: dict, spefs: dict, net_caps: dict) -> None:
    """One SPEF file for the flat top from those of its blocks, spefs
    ({cell: nets})."""
    # pylint: disable=too-many-locals,too-many-branches
    parent: dict = {}    # the top's net bits that a feed-through of a block joins

    def root(bit):
        while parent.get(bit, bit) != bit:
            bit = parent[bit]
        return bit

    names: dict = {}     # net bit: the name of the top's net, a port's first
    for table in (design["ports"], {k: v for k, v in design["netnames"].items() if not v.get("hide_name")},
                  design["netnames"]):
        for name, entry in table.items():
            for bit_name, bit in zip(bit_names(name, entry), entry["bits"], strict=True):
                names.setdefault(bit, spef_bit(bit_name))

    # What each instance's ports are on, and the wires that reach them
    bits_of: dict = {}
    pins_on: dict = {}   # net bit: [(pin, direction)] of the cells that are not blocks
    caps_on: dict = {}
    for instance, cell in design["cells"].items():
        kind = cell["type"]
        bits_of[instance] = {}
        for pin, bits in cell["connections"].items():
            port = design["blocks"].get(kind, {}).get(pin, {"bits": bits})
            for bit_name, bit in zip(bit_names(pin, port), bits, strict=True):
                if not isinstance(bit, int):    # a constant
                    continue
                caps_on[bit] = max(caps_on.get(bit, 0.0), estimated_cap(net_caps, kind, bit_name))
                if kind in BLOCKS:
                    bits_of[instance][bit_name] = bit
                    # A vector of one bit, however the netlist writes its name
                    bits_of[instance].setdefault(f"{bit_name}[0]", bit)
                else:
                    direction = "O" if cell["port_directions"].get(pin) == "output" else "I"
                    pins_on.setdefault(bit, []).append((f"{spef_escape(instance)}:{spef_bit(bit_name)}", direction))
        for net in spefs.get(kind, []):
            on = [bits_of[instance][unescape(p)] for p in net.ports if unescape(p) in bits_of[instance]]
            for bit in on[1:]:
                if root(on[0]) != root(bit):
                    parent[root(bit)] = root(on[0])

    joined: dict = {}

    def joined_net(bit) -> Joined:
        return joined.setdefault(root(bit), Joined(names[root(bit)]))

    with gzip.open(path, "wt", encoding="utf-8", compresslevel=1) as out:
        out.write(f'*SPEF "IEEE 1481-1998"\n*DESIGN "{V["BAKE_TOP"]}"\n*DATE "-"\n*VENDOR "bake"\n*PROGRAM "sta"\n'
                  '*VERSION "1"\n*DESIGN_FLOW "PIN_CAP NONE"\n*DIVIDER /\n*DELIMITER :\n*BUS_DELIMITER []\n'
                  "*T_UNIT 1 NS\n*C_UNIT 1 PF\n*R_UNIT 1 OHM\n*L_UNIT 1 HENRY\n\n")
        for instance, cell in design["cells"].items():
            prefix = spef_escape(instance)
            for net in spefs.get(cell["type"], []):
                on = [p for p in net.ports if unescape(p) in bits_of[instance]]
                if on:
                    joined_net(bits_of[instance][unescape(on[0])]).add(prefix, net, bits_of[instance])
                    continue
                # Inside the block, or at a port the top leaves open
                alone = Joined(f"{prefix}/{net.name}")
                alone.add(prefix, net, {})
                write_net(out, alone.name, alone.conns, alone.caps, alone.ress)
        for bit, pins in pins_on.items():
            for pin, direction in pins:
                joined_net(bit).attach(pin, direction, False, bit)
        for name, port in design["ports"].items():
            for bit_name, bit in zip(bit_names(name, port), port["bits"], strict=True):
                if isinstance(bit, int) and root(bit) in joined:
                    # A port of the design drives what is on an input
                    joined[root(bit)].attach(spef_bit(bit_name), "I" if port["direction"] == "input" else "O",
                                             True, bit)
        for bit, cap in caps_on.items():
            if cap and root(bit) in joined:
                net = joined[root(bit)]
                net.caps.append((net.node(bit), cap))
        for net in joined.values():
            write_net(out, net.name, net.conns, net.caps, net.ress)


# ---------------------------------------------------------------------------
# OpenSTA
# ---------------------------------------------------------------------------


def tcl_list(items) -> str:
    return "[list %s]" % " ".join("{%s}" % i for i in items)


def time_corner(corner: str) -> None:
    early, late = V["BAKE_STA_DERATES"][corner]
    spef = f"top.{corner}.spef.gz" if TOP_RTL else BLOCKS[V["BAKE_TOP"]]["parasitics"][corner]
    settings = {
        "corner": corner, "top": V["BAKE_TOP"], "early": early, "late": late,
        "spef": spef, "max_paths": int(V["BAKE_FLOW_OPT_MAX_PATHS"]),
    }
    lists = {
        "liberty": V["BAKE_STA_LIBERTY"][corner], "sdc": V["BAKE_SDC_FILES"], "scripts": V["BAKE_STA_SCRIPTS"],
        "netlists": [b["netlist"] for b in BLOCKS.values()] + (["top.v"] if TOP_RTL else []),
    }
    script = f"{corner}.tcl"
    with open(script, "w", encoding="utf-8") as f:
        f.writelines(f"set sta({k}) {{{v}}}\n" for k, v in settings.items())
        f.writelines(f"set sta({k}) {tcl_list(v)}\n" for k, v in lists.items())
        f.write("source corner.tcl\n")
    run_tool(["sta", "-no_splash", *V["BAKE_STA_OPTIONS"], "-exit", script], f"sta_{corner}")


CHECKS = {"max slew": "max_transition", "max capacitance": "max_capacitance",
          "min pulse width": "min_pulse_width", "min period": "min_period"}


def read_results(corner: str) -> dict:
    """What a corner's reports say, as sta.json has it."""
    result: dict = {c: {"wns": None, "tns": 0.0, "failing": 0, "endpoint": ""} for c in ("setup", "hold")}
    with open(f"reports/paths.{corner}.txt", encoding="utf-8") as f:
        for line in f:
            check, kind, slack_text, endpoint = line.split(None, 3)
            slack, entry = float(slack_text), result[check]
            if kind == "failing":
                if slack < 0:
                    entry["tns"] = round(entry["tns"] + slack, 6)
                    entry["failing"] += 1
            elif entry["wns"] is None or slack < entry["wns"]:
                entry.update(wns=slack, endpoint=endpoint.strip())
    for check in ("setup", "hold"):
        if result[check]["wns"] is None:
            raise FlowError(f"corner {corner}: no path has a {check} check, so there is no verdict: do the "
                            f"constraints reach the design? (reports/check_setup.{corner}.txt)")
    for check in CHECKS.values():
        result[check] = {"wns": None, "failing": 0, "pin": ""}
    check, pin = "", ""
    with open(f"reports/checks.{corner}.txt", encoding="utf-8") as f:
        for line in f:
            if line.strip() in CHECKS:
                check = CHECKS[line.strip()]
            elif "(VIOLATED)" in line and check:
                # A long name has a line of its own, ahead of the values
                words = line.replace("(VIOLATED)", "").split()
                slack = float(words[-1])
                entry = result[check]
                entry["failing"] += 1
                if entry["wns"] is None or slack < entry["wns"]:
                    entry.update(wns=slack, pin=words[0] if len(words) > 3 else pin)
            elif line.strip():
                pin = line.split()[0]
    result["derates"] = dict(zip(("early", "late"), V["BAKE_STA_DERATES"][corner], strict=True))
    return result


def summarise(views: dict) -> tuple:
    """(status, metrics, notes) of the corners' results."""
    metrics, notes, failed = [], [], False
    for corner, result in views.items():
        for check in ("setup", "hold"):
            for key, label, unit in (("wns", "WNS", "ns"), ("tns", "TNS", "ns"), ("failing", "failing endpoints", "")):
                metrics.append({"name": f"{corner}_{check}_{key}", "label": f"{corner} {check} {label}",
                                "value": result[check][key], "unit": unit})
        for check in ("max_transition", "max_capacitance"):
            metrics.append({"name": f"{corner}_{check}_failing", "label": f"{corner} {check} violations",
                            "value": result[check]["failing"], "unit": ""})
        violated = [f"{check} {result[check]['failing']} (worst {result[check]['wns']:g} at "
                    f"{result[check].get('endpoint') or result[check].get('pin')})"
                    for check in ("setup", "hold", *CHECKS.values()) if result[check]["failing"]]
        failed = failed or bool(violated)
        notes.append(f"{corner}: " + ("violated: " + ", ".join(violated) if violated else "all checks met"))
        with open(f"reports/annotation.{corner}.txt", encoding="utf-8") as f:
            annotation = f.read()
        for kind, what in (("unannotated", "driver(s) without parasitics, those that drive nothing included"),
                           ("partially unannotated", "net(s) with only a part of their parasitics")):
            found = re.search(rf"Found (\d+) {kind} drivers", annotation)
            if found and int(found.group(1)):
                notes.append(f"{corner}: {found.group(1)} {what} (reports/annotation.{corner}.txt)")
        with open(f"reports/check_setup.{corner}.txt", encoding="utf-8") as f:
            notes += [f"{corner}: {n} unconstrained endpoint(s) (reports/check_setup.{corner}.txt)"
                      for n in re.findall(r"There (?:are|is) (\d+) unconstrained endpoint", f.read())]
    if V["BAKE_STA_CELLS"]:
        notes.append("timed on their Liberty: " + ", ".join(V["BAKE_STA_CELLS"]))
    return ("failed" if failed else "passed"), metrics, notes


def assemble() -> None:
    """The netlist and the parasitics of a top, from its RTL and its blocks."""
    write_json(SUMMARY, {"status": "running", "stage": "elaborate", "error": ""})
    design = elaborate()
    count = sum(c["type"] in BLOCKS for c in design["cells"].values())
    log(f"{count} instance(s) of {len(BLOCKS)} block(s)")
    write_json(SUMMARY, {"status": "running", "stage": "parasitics", "error": ""})
    for corner in CORNERS:
        spefs = {cell: read_spef(block["parasitics"][corner]) for cell, block in BLOCKS.items()}
        write_top_spef(f"top.{corner}.spef.gz", design, spefs, V["BAKE_STA_NET_CAPS"])


def main() -> None:
    for directory in ("logs", "reports", V["BAKE_STA_OUTPUT"]):
        os.makedirs(directory, exist_ok=True)
    check_inputs()
    if TOP_RTL:
        assemble()
    log(f"timing {V['BAKE_TOP']}, corners {', '.join(CORNERS)}")
    write_json(SUMMARY, {"status": "running", "stage": "timing", "error": ""})
    with concurrent.futures.ThreadPoolExecutor(max(1, int(V["BAKE_FLOW_OPT_JOBS"]))) as pool:
        for _ in pool.map(time_corner, CORNERS):
            pass
    views = {corner: read_results(corner) for corner in CORNERS}
    status, metrics, notes = summarise(views)
    write_json(os.path.join(V["BAKE_STA_OUTPUT"], "sta.json"), {"views": views})
    write_json(SUMMARY, {"status": status, "stage": "timing", "error": "", "metrics": metrics, "notes": notes,
                         "inspect": [{"what": "reports", "command": "ls reports", "then": ""}]})
    for note in notes:
        log(note)


if __name__ == "__main__":
    try:
        main()
    except FlowError as error:
        log(f"ERROR\t {error}")
        write_json(SUMMARY, {"status": "failed", "stage": "sta", "error": str(error)})
        sys.exit(1)
