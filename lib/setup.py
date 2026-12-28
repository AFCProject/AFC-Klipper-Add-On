# AFCProject Automated Filament Changer
#
# Copyright (C) 2026 AFCProject
#
# This file may be distributed under the terms of the GNU GPLv3 license.
"""setup.py fallback for environments whose pip can't run a PEP 517 build.

pyproject.toml is the source of truth for afc_lib's build; this file only
exists so `pip install --no-use-pep517 -e .` has something to invoke
directly, skipping pip's PEP 517 hook-caller entirely. Keep its metadata in
sync with pyproject.toml's [project] table by hand.
"""
from setuptools import find_packages, setup

setup(
    name="afc_lib",
    version="0.1.0",
    description="Implementation library for the AFC Klipper Add-On, installed into Klipper's venv.",
    url="https://afcproject.dev",
    project_urls={"Repository": "https://github.com/AFCProject/AFC-Klipper-Add-On"},
    python_requires=">=3.8",
    package_dir={"": "src"},
    packages=find_packages(where="src"),
    package_data={"afc_lib": ["py.typed"]},
)
