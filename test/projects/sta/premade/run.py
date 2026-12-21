#!/usr/bin/env python3
"""Stands for an implementation of stage: hands on the files of stage/."""
import gzip
import os
import shutil

SOURCE = os.path.join(os.environ["STA_PROJECT"], "stage")
os.makedirs("output", exist_ok=True)
shutil.copy(os.path.join(SOURCE, "stage.v"), "output/stage.v")
for name in ("stage.sdf", "stage.lef"):
    open(os.path.join("output", name), "w", encoding="utf-8").close()
for corner in ("TT", "SS"):
    with open(f"output/stage_{corner}.lib", "w", encoding="utf-8") as lib:
        lib.write("library(stage) { }\n")
    if os.environ.get("STA_NO_SPEF"):
        continue
    with gzip.open(f"output/stage.{corner}.spef.gz", "wb") as out, open(f"{SOURCE}/stage.spef", "rb") as spef:
        out.write(spef.read())
