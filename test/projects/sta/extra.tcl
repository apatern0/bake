report_checks -digits 4 -fields {cap slew} -from [get_pins {gen_stages[0].u_stage/u_ff/CK}] -to [get_pins {gen_stages[1].u_stage/u_ff/D}] > reports/stage_to_stage.$sta(corner).txt
