# Deployment configs

One config per deployment and mode: `<Species>-<deployment>-postfacto.yaml` for Lab Mode exports,
`-causal.yaml` for Simulation Mode replays. Each holds what is particular to the tag (input file, sample
rate, sensor signs, mount and package moves, depth estimation, track model) with comments giving the
evidence for each choice. Settings left out take the defaults in `src/biologger_sim/core/types.py`.

A published track is a variant of its deployment's config: dead reckoning instead of pinning
(`dead_reckoning.track_model: dead_reckoning`), a speed model, or an ocean current
(`dead_reckoning.current_correction.donor`). Variants are not kept as separate files here. The exact
configuration of every exported run is in its track bundle: `config.yaml` there is fully resolved (every
default written out), and the bundle's provenance gives the biologger-sim commit it was made with.

`tests/unit/test_deployment_configs.py` loads every config in this folder, so a schema change that breaks
one fails the tests.
