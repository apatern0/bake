#!/bin/bash
mkdir -p output
touch output/${BAKE_CELL}.v
touch output/${BAKE_CELL}.sdf
touch output/${BAKE_CELL}_tc.lib
# What the flow elaborates: the top and its parameters (a dict is JSON here)
echo '${BAKE_TOP} ${BAKE_TOP_PARAMETERS}' > output/elaborated.txt
