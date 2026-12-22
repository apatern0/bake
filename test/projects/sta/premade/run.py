#!/usr/bin/env python3
"""Stands for an implementation of stage: hands on the files of stage/."""
import gzip
import os
import shutil

SOURCE = os.path.join(os.environ["STA_PROJECT"], "stage")
os.makedirs("output", exist_ok=True)
shutil.copy(os.path.join(SOURCE, "stage.v"), "output/stage.v")
if not os.environ.get("STA_NO_SDC"):
    shutil.copy(os.path.join(SOURCE, "stage.sdc"), "output/stage.sdc")
for name in ("stage.sdf", "stage.lef", "stage.libs.lef", "stage.def.gz"):
    with open(os.path.join("output", name), "w", encoding="utf-8") as f:
        f.write("VERSION 5.8 ;\nMACRO stage\nEND stage\n" if name.endswith(".lef") else "")
for corner in ("TT", "SS"):
    with open(f"output/stage_{corner}.lib", "w", encoding="utf-8") as lib:
        lib.write("library(stage) { }\n")
    if os.environ.get("STA_NO_SPEF"):
        continue
    with gzip.open(f"output/stage.{corner}.spef.gz", "wb") as out, open(f"{SOURCE}/stage.spef", "rb") as spef:
        out.write(spef.read())
