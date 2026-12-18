## Summary

<!-- What changes and why, with numbers where they exist. -->

## Kind of change

- [ ] Docs only
- [ ] Refactor (no output change intended)
- [ ] Bug fix
- [ ] New opt-in option or method
- [ ] Change to default output

## Regression checks

See the [testing and regression protocol](../docs/source/testing.rst) for which checks each
kind of change needs.

- [ ] CI passes (unit, R parity, golden exports, docs build)
- [ ] Bug fix: a test that fails without the fix
- [ ] New option: a registry entry whose R value keeps `strict_r_parity` output unchanged
- [ ] Goldens: untouched, or regenerated with the reason and size of the change in the commit
- [ ] Published tracks: re-exported and compared with `diff-bundles` (each difference listed below)
- [ ] Variant trial on every deployment (results below)

## Reproduction and trial results

<!-- diff-bundles summary per published track; trial table. Delete if not needed. -->
