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

# OpenSTA: the design at one corner, setup and hold. run.py sources it after
# sta(...): the corner, the top, the files, the derates, max_paths and the
# scripts of config.sta.scripts, which see sta(corner). It writes reports/,
# of which run.py reads paths.<corner>.txt and checks.<corner>.txt.

foreach file $sta(liberty) { read_liberty $file }
foreach file $sta(netlists) { read_verilog $file }
link_design $sta(top)
foreach file $sta(sdc) { read_sdc $file }

# Post-layout: the clocks as their trees make them (a virtual one keeps its latency)
set_propagated_clock [all_clocks]
set_operating_conditions -analysis_type on_chip_variation
set_timing_derate -early $sta(early)
set_timing_derate -late $sta(late)
read_spef $sta(spef)

set rpt reports
report_parasitic_annotation -report_unannotated > $rpt/annotation.$sta(corner).txt
check_setup -verbose > $rpt/check_setup.$sta(corner).txt

# One line per path: the worst of each check, then the failing endpoints
set out [open $rpt/paths.$sta(corner).txt w]
foreach {check delay} {setup max hold min} {
  report_checks -path_delay $delay -group_count 50 -format full_clock_expanded -fields {slew cap net} \
      > $rpt/$check.$sta(corner).txt
  foreach end [find_timing_paths -path_delay $delay -group_count 1] {
    puts $out "$check worst [get_property $end slack] [get_full_name [get_property $end endpoint]]"
  }
  foreach end [find_timing_paths -path_delay $delay -group_count $sta(max_paths) -slack_max 0] {
    puts $out "$check failing [get_property $end slack] [get_full_name [get_property $end endpoint]]"
  }
}
close $out

report_check_types -violators -digits 4 -max_slew -max_capacitance -min_pulse_width -min_period \
    > $rpt/checks.$sta(corner).txt

foreach script $sta(scripts) {
  puts "sta: sourcing $script"
  source $script
}
exit
