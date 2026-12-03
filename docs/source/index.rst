.. Biologger Sim documentation master file

====================================
Biologger Sim Documentation
====================================

**Real-time simulation environment for marine animal tracking and behavioral prediction**

Biologger Sim is a simulation framework for developing and validating biologger algorithms. It
runs in two modes (the "Dual-Mode" architecture):

1. **Lab Mode**: High-precision, acausal processing (each estimate may use later samples) for
   post-hoc analysis.
2. **Simulation Mode**: Real-time, causal processing (each estimate uses only past samples) for
   on-tag algorithm development.

Biologger Sim streams its output over ZeroMQ to **NVIDIA Omniverse**, which renders it in 3D.

.. image:: https://img.shields.io/badge/python-3.10+-blue.svg
   :target: https://www.python.org/downloads/
   :alt: Python Version

.. image:: https://img.shields.io/badge/license-Apache--2.0-green.svg
   :target: https://github.com/lhzn-io/biologger-sim/blob/main/LICENSE
   :alt: License

Features
========

**Dual-Mode Processing**
   - **Lab Mode**: Replicates R-based post-hoc analysis with batch calibration and acausal
     filtering.
   - **Simulation Mode**: Reproduces the real-time constraints of a tag with causal filtering and
     online calibration.

**High-Fidelity Visualization**
   - ZeroMQ integration with NVIDIA Omniverse.
   - Real-time streaming of sensor data and derived metrics.

**Configurable Pipelines**
   - YAML-based configuration for species-specific parameters.
   - Custom sensor fusion and behavioral classification models.

Quick Start
===========

.. code-block:: bash

   # Install from source
   git clone https://github.com/lhzn-io/biologger-sim.git
   cd biologger-sim
   micromamba env create -f environment.yml
   micromamba activate biologger-sim
   pip install -e .

   # Run simulation (streaming mode)
   python -m biologger_sim --config config/Swordfish-RED001_20220812_19A0564-causal.yaml

Documentation
=============

.. toctree::
   :maxdepth: 2
   :caption: Contents

   getting_started
   pipelines
   tracks
   processors
   design/simulation_architecture
   visualization/index
   api
   references

Indices and tables
==================

* :ref:`genindex`
* :ref:`search`
