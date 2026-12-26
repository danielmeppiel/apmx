# run.yml package-factory fixture

`.github/workflows/run-selftest-package.yml` and `run-selftest-platform.yml` run this
directory as an APM package (`danielmeppiel/apmx/tests/fixtures/run-workflow-package#<sha>`)
against `../run-workflow-workspace`, with the hermetic protocol actor: no
model is called.

Like many factories, it brings its own skills from its own repository. One of them, in
`skills/json`, has another name than its folder. The platform self-test takes the package
all the way: agent, checks, signature, gate.

`.apm/` is empty: APM requires a package to have primitives, dependencies or
an `.apm/` directory.
